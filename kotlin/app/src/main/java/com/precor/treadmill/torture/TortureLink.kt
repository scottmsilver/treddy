package com.precor.treadmill.torture

import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.ble.BleTreadmillEngine
import com.precor.treadmill.ble.KeepAliveSample
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.ble.TimedFrame
import com.precor.treadmill.ble.TreddyBleProtocol
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.models.LogResponse
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withTimeoutOrNull

/** Everything the torture test does to the treadmill, in one place it can be faked. */
interface TortureLink {
    val connected: StateFlow<Boolean>
    val activeTransport: StateFlow<String>
    val keepAlives: SharedFlow<KeepAliveSample>
    fun nowMs(): Long
    fun latestFrame(): TimedFrame?
    /** Counts a person's stops (screen, voice, coach); the app's own invalidations do not move it. */
    fun stopGeneration(): Long
    suspend fun mode(): String
    suspend fun setMode(mode: String)
    fun dropLink()
    suspend fun quickStart(mph: Double, minutes: Int)
    /** Load a program of (seconds, mph) intervals, call [beforeStart] (which may throw), then start it. */
    suspend fun startIntervals(intervals: List<Pair<Int, Double>>, beforeStart: () -> Unit = {})
    suspend fun stop()
    suspend fun emergencyStop()
    suspend fun fetchLog(lines: Int): LogResponse
    fun setAutoTiming(timing: SmartGattPort.AutoTiming?)
    fun startAutoOnBridge(on: Boolean)
    fun keepRunsOutOfHistory(on: Boolean)
    /** Stop (or resume) renewing the board's lease: the last resort when a stop cannot be confirmed. */
    fun holdKeepAlives(on: Boolean)
}

fun TreddyBleProtocol.StateNotifyFrame.running(): Boolean = flags and TreddyBleProtocol.FLAG_RUNNING != 0
fun TreddyBleProtocol.StateNotifyFrame.speedTenths(): Int = maxOf(emuSpeedTenths, busSpeedTenths)
/** No workout and the board commanding zero; the belt may still be slowing. */
fun TreddyBleProtocol.StateNotifyFrame.commandedStop(): Boolean = !running() && emuSpeedTenths <= 0
/** No workout and the belt reads zero. A belt speed the board has not seen (-1) is not rest. */
fun TreddyBleProtocol.StateNotifyFrame.atRest(): Boolean = commandedStop() && busSpeedTenths == 0

/**
 * The first report that arrived after [afterMs], within [ms]; null if none. A report from before
 * the question (or from a link that has since dropped) proves nothing about now.
 */
suspend fun TortureLink.frameAfter(afterMs: Long, ms: Long): TimedFrame? = withTimeoutOrNull(ms) {
    var f = latestFrame()
    while (f == null || f.atMs <= afterMs || !connected.value) {
        delay(50L)
        f = latestFrame()
    }
    f
}
fun TreddyBleProtocol.StateNotifyFrame.lastRunPending(): Boolean = flags and TreddyBleProtocol.FLAG_LAST_RUN_PENDING != 0

class EngineTortureLink(
    private val engine: BleTreadmillEngine,
    private val smart: SmartGattPort,
    private val prefs: ServerPreferences,
    private val stopFence: StopFence,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
) : TortureLink {
    override val connected: StateFlow<Boolean> = engine.connected
    override val activeTransport: StateFlow<String> = engine.activeTransport
    override val keepAlives: SharedFlow<KeepAliveSample> = engine.keepAlives
    override fun nowMs(): Long = clockMs()
    override fun latestFrame(): TimedFrame? = engine.latestFrame()
    override fun stopGeneration(): Long = stopFence.ownerStops()
    override suspend fun mode(): String = prefs.transportMode.first()
    override suspend fun setMode(mode: String) = prefs.setTransportMode(mode)
    override fun dropLink() = smart.dropLinkForTest()
    override suspend fun quickStart(mph: Double, minutes: Int) {
        // An empty belt: weight only feeds the calorie estimate, which nobody keeps.
        engine.quickStart(speed = mph, incline = 0.0, durationMinutes = minutes, weightLbs = 150, vestLbs = 0)
    }
    override suspend fun startIntervals(intervals: List<Pair<Int, Double>>, beforeStart: () -> Unit) {
        val program = Program(
            name = "Torture intervals",
            intervals = intervals.mapIndexed { i, (s, mph) ->
                Interval(name = "Stage ${i + 1}", duration = s.toDouble(), speed = mph, incline = 0.0)
            },
        )
        // Load first (several writes), then start with one write after a last check for a Stop.
        engine.pushAndCommitProgram(program, TreddyBleProtocol.ProgCommitAction.LOAD, weightLbs = 150, vestLbs = 0)
        beforeStart()
        engine.startLoadedProgram()
    }
    override suspend fun stop() { engine.stopProgram() }
    override suspend fun emergencyStop() { engine.emergencyStop() }
    override suspend fun fetchLog(lines: Int): LogResponse = engine.fetchLog(lines)
    override fun setAutoTiming(timing: SmartGattPort.AutoTiming?) { smart.autoTimingOverride = timing }
    override fun startAutoOnBridge(on: Boolean) { smart.startAutoOnBridgeForTest = on }
    override fun keepRunsOutOfHistory(on: Boolean) { engine.keepRunsOutOfHistory = on }
    override fun holdKeepAlives(on: Boolean) { engine.holdKeepAlivesForTest = on }
}
