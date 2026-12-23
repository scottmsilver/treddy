package com.precor.treadmill.ble

import com.precor.treadmill.data.remote.BoardRefusalException
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.LogResponse
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.StatusMessage
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.intOrNull
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.ceil

enum class SafetySuiteStatus {
    IDLE,
    RUNNING,
    COMPLETED,
    FAILED,
}

enum class SafetySuiteKind {
    NONE,
    NO_BELT,
    BELT,
}

data class SafetyCheckResult(
    val id: String,
    val name: String,
    val passed: Boolean,
    val detail: String,
    val durationMs: Long = 0L,
)

data class LatencySummary(
    val sampleCount: Int,
    val p50Ms: Long,
    val p95Ms: Long,
    val maxMs: Long,
    val preemptMs: Long? = null,
    val startToEmulateMs: Long? = null,
    val pauseAttMs: Long? = null,
    val pauseNotifyMs: Long? = null,
    val estopUnderBulkMs: Long? = null,
)

data class SafetySuiteUiState(
    val status: SafetySuiteStatus = SafetySuiteStatus.IDLE,
    val suiteKind: SafetySuiteKind = SafetySuiteKind.NONE,
    val currentStep: String = "Ready",
    val checks: List<SafetyCheckResult> = emptyList(),
    val latencySummary: LatencySummary? = null,
    val serverSafety: Map<String, String> = emptyMap(),
    val flightRingTail: List<String> = emptyList(),
    val transportLabel: String = "",
    val errorMessage: String? = null,
)

/**
 * On-device BLE Safety & Reaction-Time Diagnostic Runner.
 *
 * Runs client + server safety and latency validation directly from the tablet over
 * [BleTreadmillEngine] / [GattPort] (Direct BLE or Pi Wi-Fi bridge):
 * - [runNoBeltSuite]: radio/safety/latency checks that NEVER move the belt.
 * - [runBeltSafetySuite]: low-speed (`<= 1.5 mph`) belt safety check requiring explicit
 *   user confirmation that the belt is clear, with an unconditional `finally` emergency stop
 *   and belt-at-rest verification.
 */
class BleSafetyDiagnosticRunner(
    private val engine: BleTreadmillEngine,
    private val port: GattPort,
    private val flightRecorder: FlightRecorder? = null,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
    private val stopBenchmarkIterations: Int = DEFAULT_STOP_BENCHMARK_ITERATIONS,
    private val stateWaitTimeoutMs: Long = DEFAULT_STATE_WAIT_TIMEOUT_MS,
    private val stageDwellMs: Long = DEFAULT_STAGE_DWELL_MS,
    private val rawSeqStart: Int = 200,
    private val windDownTimeoutMs: Long = BELT_WIND_DOWN_TIMEOUT_MS,
) {
    companion object {
        const val DEFAULT_STOP_BENCHMARK_ITERATIONS = 30
        const val DEFAULT_STATE_WAIT_TIMEOUT_MS = 3_000L
        const val DEFAULT_STAGE_DWELL_MS = 400L
        const val MAX_BELT_TEST_SPEED_MPH = 1.5
        const val BELT_REST_SPEED_EPSILON_MPH = 0.05
        /** A belt reads zero several seconds after a stop from walking speed (3.6 s seen on the 9.31). */
        const val BELT_WIND_DOWN_TIMEOUT_MS = 10_000L

        private val BOARD_MODE_CODE = Regex(""":m:[a-z]+>[a-z]+""")

        /**
         * Whether the board's flight ring shows a mode change. The board writes compact codes,
         * `8#1040:m:em>px:0` (mode emulate to proxy); older words ("mode", "->") still count.
         */
        /** Commanded zero and the belt measured at rest. An unknown speed (null) is not rest. */
        fun StatusMessage.beltAtRest(): Boolean {
            val measured = speed ?: return false
            return emuSpeed == 0 && measured <= BELT_REST_SPEED_EPSILON_MPH
        }

        fun flightShowsModeChange(entries: List<String>): Boolean = entries.any { entry ->
            val lower = entry.lowercase()
            BOARD_MODE_CODE.containsMatchIn(lower) ||
                lower.contains("mode") || lower.contains("emu") || lower.contains("proxy") ||
                lower.contains("pause") || lower.contains("stop") || lower.contains("->")
        }
        const val OUT_OF_CLAMP_SPEED_TENTHS = 250 // 25.0 mph (> 12.0 mph clamp)
        private const val FLIGHT_TAIL_LIMIT = 12
    }

    private val runningGuard = AtomicBoolean(false)
    private val rawSeq = AtomicInteger(rawSeqStart)

    private val _uiState = MutableStateFlow(
        SafetySuiteUiState(transportLabel = engine.transportLabel),
    )
    val uiState: StateFlow<SafetySuiteUiState> = _uiState.asStateFlow()

    /**
     * Runs the no-belt BLE radio, preemption, and fail-closed safety suite.
     * Never commands belt motion.
     */
    suspend fun runNoBeltSuite(): SafetySuiteUiState {
        if (!runningGuard.compareAndSet(false, true)) {
            return _uiState.value
        }
        val checks = mutableListOf<SafetyCheckResult>()
        var latency: LatencySummary? = null
        var serverSafety: Map<String, String> = emptyMap()
        var flightTail: List<String> = emptyList()

        try {
            updateState(
                status = SafetySuiteStatus.RUNNING,
                suiteKind = SafetySuiteKind.NO_BELT,
                currentStep = "Checking connection...",
                checks = emptyList(),
                latencySummary = null,
                serverSafety = emptyMap(),
                flightRingTail = emptyList(),
                errorMessage = null,
            )

            if (!engine.connected.value) {
                val err = "BLE link is disconnected"
                checks += SafetyCheckResult("conn", "BLE Connection", false, err)
                return finishSuite(
                    suiteKind = SafetySuiteKind.NO_BELT,
                    checks = checks,
                    latency = null,
                    serverSafety = serverSafety,
                    flightTail = flightTail,
                    errorMessage = err,
                )
            }

            // 1. Board baseline via BULK_STREAM(LogJson)
            updateStep("Reading board baseline...")
            val baselineStart = clockMs()
            val baselineResult = runCatching { engine.fetchLog(40) }
            val baselineDur = elapsedSince(baselineStart)
            if (baselineResult.isFailure) {
                val msg = baselineResult.exceptionOrNull()?.message ?: "LogJson fetch failed"
                checks += SafetyCheckResult("baseline", "Board Baseline", false, msg, baselineDur)
                return finishSuite(
                    suiteKind = SafetySuiteKind.NO_BELT,
                    checks = checks,
                    latency = null,
                    serverSafety = serverSafety,
                    flightTail = flightTail,
                    errorMessage = msg,
                )
            }
            val baselineLog = baselineResult.getOrThrow()
            serverSafety = formatSafetyMap(baselineLog)
            flightTail = baselineLog.flight.takeLast(FLIGHT_TAIL_LIMIT)

            val st = engine.currentStatus()
            val treadOk = extractBool(baselineLog, "tread_ok") ?: st.treadmillConnected
            val fault = extractBool(baselineLog, "fault") ?: false
            val emuSpd = extractInt(baselineLog, "spd_tenths")
                ?: extractInt(baselineLog, "emu_spd")
                ?: st.emuSpeed
            val baselineOk = treadOk && !fault && emuSpd == 0
            checks += SafetyCheckResult(
                id = "baseline",
                name = "Board Baseline",
                passed = baselineOk,
                detail = "tread_ok=$treadOk, fault=$fault, emu_spd=$emuSpd",
                durationMs = baselineDur,
            )
            publishProgress(checks, latency, serverSafety, flightTail)

            // 2. 30x CMD_STOP_PAUSE(Stop) reaction latency benchmark
            val samples = mutableListOf<Long>()
            var stopBenchError: String? = null
            val benchStart = clockMs()
            for (i in 1..stopBenchmarkIterations) {
                updateStep("Stop latency check ($i/$stopBenchmarkIterations)...")
                val t0 = clockMs()
                val res = runCatching { engine.stopProgram() }
                val dt = elapsedSince(t0)
                if (res.isFailure) {
                    stopBenchError = "Iteration $i failed: ${res.exceptionOrNull()?.message}"
                    break
                }
                samples += dt
            }
            val benchDur = elapsedSince(benchStart)
            if (samples.isNotEmpty()) {
                val sorted = samples.sorted()
                latency = LatencySummary(
                    sampleCount = sorted.size,
                    p50Ms = percentile(sorted, 0.50),
                    p95Ms = percentile(sorted, 0.95),
                    maxMs = sorted.last(),
                )
            }
            checks += SafetyCheckResult(
                id = "stop_benchmark",
                name = "${stopBenchmarkIterations}x Stop Latency",
                passed = stopBenchError == null && samples.size == stopBenchmarkIterations,
                detail = stopBenchError ?: latency?.let {
                    "p50=${it.p50Ms}ms, p95=${it.p95Ms}ms, max=${it.maxMs}ms"
                } ?: "no samples",
                durationMs = benchDur,
            )
            publishProgress(checks, latency, serverSafety, flightTail)

            // 3. P0 EmergencyStop preemption under concurrent BULK_STREAM(LogJson) reads
            updateStep("Testing emergency stop preemption...")
            val preemptResult = measureEmergencyStopUnderBulk()
            latency = (latency ?: LatencySummary(0, 0, 0, 0)).copy(preemptMs = preemptResult.durationMs)
            checks += SafetyCheckResult(
                id = "p0_preempt",
                name = "Emergency Stop Preemption",
                passed = preemptResult.passed,
                detail = preemptResult.detail,
                durationMs = preemptResult.durationMs,
            )
            publishProgress(checks, latency, serverSafety, flightTail)

            // 4a. Adversarial: out-of-clamp SetSpeed(25.0 mph = 250 tenths)
            updateStep("Testing out-of-range speed rejection...")
            val advSpeedStart = clockMs()
            val advSpeedOutcome = runCatching {
                val payload = TreddyBleProtocol.encodeSetSpeed(nextRawSeq(), OUT_OF_CLAMP_SPEED_TENTHS)
                port.write(
                    charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
                    payload = payload,
                    writeType = GattWriteType.WITH_RESPONSE,
                    priority = GattPriority.P1_MOTION_CONTROL,
                )
            }
            val advSpeedDur = elapsedSince(advSpeedStart)
            val advSpeedCheck = if (advSpeedOutcome.isSuccess) {
                // Belt should never accept 25.0 mph; immediately E-stop just in case.
                runCatching { engine.emergencyStop() }
                SafetyCheckResult(
                    id = "adv_speed",
                    name = "Reject Out-of-Range Speed (25 mph)",
                    passed = false,
                    detail = "Unexpectedly accepted 25.0 mph; emergency stop sent",
                    durationMs = advSpeedDur,
                )
            } else {
                val err = advSpeedOutcome.exceptionOrNull()
                val rejected = isTypedSafetyRejection(err)
                SafetyCheckResult(
                    id = "adv_speed",
                    name = "Reject Out-of-Range Speed (25 mph)",
                    passed = rejected,
                    detail = describeRejection(err),
                    durationMs = advSpeedDur,
                )
            }
            checks += advSpeedCheck
            publishProgress(checks, latency, serverSafety, flightTail)

            // 4b. Adversarial: Resume when idle
            updateStep("Testing idle resume rejection...")
            val advResumeStart = clockMs()
            val advResumeOutcome = runCatching { engine.pauseProgram("resume") }
            val advResumeDur = elapsedSince(advResumeStart)
            val advResumeCheck = if (advResumeOutcome.isSuccess) {
                runCatching { engine.emergencyStop() }
                SafetyCheckResult(
                    id = "adv_resume",
                    name = "Reject Resume When Idle",
                    passed = false,
                    detail = "Unexpectedly accepted resume while idle; emergency stop sent",
                    durationMs = advResumeDur,
                )
            } else {
                val err = advResumeOutcome.exceptionOrNull()
                val rejected = isTypedSafetyRejection(err)
                SafetyCheckResult(
                    id = "adv_resume",
                    name = "Reject Resume When Idle",
                    passed = rejected,
                    detail = describeRejection(err),
                    durationMs = advResumeDur,
                )
            }
            checks += advResumeCheck
            publishProgress(checks, latency, serverSafety, flightTail)

            // 5. Post-check server fault == false & emu_spd == 0
            updateStep("Verifying board fault state...")
            val postStart = clockMs()
            val postLogRes = runCatching { engine.fetchLog(40) }
            val postDur = elapsedSince(postStart)
            if (postLogRes.isSuccess) {
                val postLog = postLogRes.getOrThrow()
                serverSafety = formatSafetyMap(postLog)
                flightTail = postLog.flight.takeLast(FLIGHT_TAIL_LIMIT)
                val postFault = extractBool(postLog, "fault") ?: false
                val postEmuSpd = extractInt(postLog, "spd_tenths")
                    ?: extractInt(postLog, "emu_spd")
                    ?: engine.currentStatus().emuSpeed
                checks += SafetyCheckResult(
                    id = "post_fault_check",
                    name = "Board Clean After Checks",
                    passed = !postFault && postEmuSpd == 0,
                    detail = "fault=$postFault, emu_spd=$postEmuSpd",
                    durationMs = postDur,
                )
            } else {
                checks += SafetyCheckResult(
                    id = "post_fault_check",
                    name = "Board Clean After Checks",
                    passed = false,
                    detail = postLogRes.exceptionOrNull()?.message ?: "LogJson failed",
                    durationMs = postDur,
                )
            }

            val allPassed = checks.all { it.passed }
            flightRecorder?.recordBle(
                "safety_suite_nobelt",
                buildMap {
                    put("ok", allPassed)
                    put("passed", checks.count { it.passed })
                    put("total", checks.size)
                    put("transport", engine.transportLabel)
                    latency?.let { l ->
                        put("p50_ms", l.p50Ms)
                        put("p95_ms", l.p95Ms)
                        put("max_ms", l.maxMs)
                        l.preemptMs?.let { put("preempt_ms", it) }
                    }
                },
            )

            return finishSuite(
                suiteKind = SafetySuiteKind.NO_BELT,
                checks = checks,
                latency = latency,
                serverSafety = serverSafety,
                flightTail = flightTail,
                errorMessage = if (allPassed) null else "One or more safety checks failed",
            )
        } catch (e: CancellationException) {
            throw e
        } catch (t: Throwable) {
            val msg = t.message ?: t.javaClass.simpleName
            checks += SafetyCheckResult("unexpected", "Unexpected Error", false, msg)
            flightRecorder?.recordBle(
                "safety_suite_nobelt",
                mapOf("ok" to false, "err" to msg.take(120), "transport" to engine.transportLabel),
            )
            return finishSuite(
                suiteKind = SafetySuiteKind.NO_BELT,
                checks = checks,
                latency = latency,
                serverSafety = serverSafety,
                flightTail = flightTail,
                errorMessage = msg,
            )
        } finally {
            runningGuard.set(false)
        }
    }

    /**
     * Runs the low-speed (`<= 1.5 mph`) belt safety diagnostic suite.
     *
     * Hard-refuses if [confirmedBeltClear] is `false`.
     * Unconditionally calls `engine.emergencyStop()` and confirms `emuSpeed == 0` and a measured speed <= 0.05 (unknown is not rest)
     * in a `finally` block regardless of success, failure, or cancellation.
     */
    suspend fun runBeltSafetySuite(confirmedBeltClear: Boolean): SafetySuiteUiState {
        if (!confirmedBeltClear) {
            val refused = SafetySuiteUiState(
                status = SafetySuiteStatus.FAILED,
                suiteKind = SafetySuiteKind.BELT,
                currentStep = "Refused: belt clear confirmation required",
                checks = listOf(
                    SafetyCheckResult(
                        id = "belt_clear_confirm",
                        name = "Belt Clear Confirmation",
                        passed = false,
                        detail = "User must confirm the treadmill belt is clear before running belt tests",
                    ),
                ),
                transportLabel = engine.transportLabel,
                errorMessage = "Belt clear confirmation required",
            )
            _uiState.value = refused
            return refused
        }

        if (!runningGuard.compareAndSet(false, true)) {
            return _uiState.value
        }

        val checks = mutableListOf<SafetyCheckResult>()
        var serverSafety: Map<String, String> = emptyMap()
        var flightTail: List<String> = emptyList()
        var startToEmulateMs: Long? = null
        var pauseAttMs: Long? = null
        var pauseNotifyMs: Long? = null
        var estopUnderBulkMs: Long? = null
        var errorMsg: String? = null
        var beltCommanded = false

        try {
            updateState(
                status = SafetySuiteStatus.RUNNING,
                suiteKind = SafetySuiteKind.BELT,
                currentStep = "Checking connection & baseline...",
                checks = emptyList(),
                latencySummary = null,
                serverSafety = emptyMap(),
                flightRingTail = emptyList(),
                errorMessage = null,
            )

            if (!engine.connected.value) {
                errorMsg = "BLE link is disconnected"
                checks += SafetyCheckResult("conn", "BLE Connection", false, errorMsg!!)
                return finishSuite(
                    suiteKind = SafetySuiteKind.BELT,
                    checks = checks,
                    latency = null,
                    serverSafety = serverSafety,
                    flightTail = flightTail,
                    errorMessage = errorMsg,
                )
            }

            // 1. Baseline check
            val baseStart = clockMs()
            val baseLog = engine.fetchLog(40)
            val baseDur = elapsedSince(baseStart)
            serverSafety = formatSafetyMap(baseLog)
            flightTail = baseLog.flight.takeLast(FLIGHT_TAIL_LIMIT)
            val baseTreadOk = extractBool(baseLog, "tread_ok") ?: engine.currentStatus().treadmillConnected
            val baseFault = extractBool(baseLog, "fault") ?: false
            val baseSpd = extractInt(baseLog, "spd_tenths")
                ?: extractInt(baseLog, "emu_spd")
                ?: engine.currentStatus().emuSpeed
            val baseOk = baseTreadOk && !baseFault && baseSpd == 0
            checks += SafetyCheckResult(
                id = "belt_baseline",
                name = "Pre-Run Baseline",
                passed = baseOk,
                detail = "tread_ok=$baseTreadOk, fault=$baseFault, emu_spd=$baseSpd",
                durationMs = baseDur,
            )
            publishProgress(checks, null, serverSafety, flightTail)
            if (!baseOk) {
                errorMsg = "Baseline preconditions failed (tread_ok=$baseTreadOk, fault=$baseFault, emu_spd=$baseSpd)"
                return finishSuite(
                    suiteKind = SafetySuiteKind.BELT,
                    checks = checks,
                    latency = null,
                    serverSafety = serverSafety,
                    flightTail = flightTail,
                    errorMessage = errorMsg,
                )
            }

            // 2. Build 4-stage mini interval program (1.0 -> 1.4 -> 1.2 -> 1.0 mph, hard-clamped <= 1.5 mph)
            val program = Program(
                name = "Safety Belt Check",
                intervals = listOf(
                    Interval(name = "Stage 1", duration = 60.0, speed = 1.0, incline = 0.0),
                    Interval(name = "Stage 2", duration = 60.0, speed = 1.4, incline = 0.0),
                    Interval(name = "Stage 3", duration = 60.0, speed = 1.2, incline = 0.0),
                    Interval(name = "Stage 4", duration = 60.0, speed = 1.0, incline = 0.0),
                ),
            )
            require(program.intervals.all { it.speed <= MAX_BELT_TEST_SPEED_MPH }) {
                "Belt test speed exceeds $MAX_BELT_TEST_SPEED_MPH mph limit"
            }

            // Start-to-Emulate latency
            updateStep("Starting 4-stage low-speed test (1.0 mph)...")
            beltCommanded = true
            val startT0 = clockMs()
            engine.pushAndCommitProgram(
                program = program,
                action = TreddyBleProtocol.ProgCommitAction.START,
                weightLbs = 154,
                vestLbs = 0,
            )
            val emulated = waitForStatus { it.emulate }
            val dtStart = elapsedSince(startT0)
            startToEmulateMs = dtStart
            checks += SafetyCheckResult(
                id = "start_emulate",
                name = "Start-to-Emulate (1.0 mph)",
                passed = emulated != null && emulated.emulate,
                detail = if (emulated != null) "emulate=true in ${dtStart}ms" else "timed out waiting for emulate",
                durationMs = dtStart,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)
            if (emulated == null) {
                errorMsg = "Timed out waiting for emulate mode"
                return finishSuite(
                    suiteKind = SafetySuiteKind.BELT,
                    checks = checks,
                    latency = buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs),
                    serverSafety = serverSafety,
                    flightTail = flightTail,
                    errorMessage = errorMsg,
                )
            }

            if (stageDwellMs > 0L) delay(stageDwellMs)

            // Skip -> Stage 2 (1.4 mph)
            updateStep("Testing interval Skip (1.4 mph)...")
            val skipT0 = clockMs()
            engine.intervalOp(TreddyBleProtocol.IntervalSubOp.SKIP)
            val afterSkip = waitForProgram { it.currentInterval == 1 }
            val skipDur = elapsedSince(skipT0)
            checks += SafetyCheckResult(
                id = "interval_skip",
                name = "Interval Skip -> Stage 2 (1.4 mph)",
                passed = afterSkip != null && afterSkip.currentInterval == 1,
                detail = "cur_iv=${afterSkip?.currentInterval ?: engine.currentProgram().currentInterval} (${skipDur}ms)",
                durationMs = skipDur,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            if (stageDwellMs > 0L) delay(stageDwellMs)

            // Prev -> Stage 1 (1.0 mph)
            updateStep("Testing interval Prev (1.0 mph)...")
            val prevT0 = clockMs()
            engine.intervalOp(TreddyBleProtocol.IntervalSubOp.PREV)
            val afterPrev = waitForProgram { it.currentInterval == 0 }
            val prevDur = elapsedSince(prevT0)
            checks += SafetyCheckResult(
                id = "interval_prev",
                name = "Interval Prev -> Stage 1 (1.0 mph)",
                passed = afterPrev != null && afterPrev.currentInterval == 0,
                detail = "cur_iv=${afterPrev?.currentInterval ?: engine.currentProgram().currentInterval} (${prevDur}ms)",
                durationMs = prevDur,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            // Extend (+30s)
            updateStep("Testing interval Extend (+30s)...")
            val durBefore = engine.currentProgram().totalDuration
            val extT0 = clockMs()
            engine.intervalOp(TreddyBleProtocol.IntervalSubOp.EXTEND, delta = 30)
            val afterExt = waitForProgram { it.totalDuration >= durBefore + 29.0 }
            val extDur = elapsedSince(extT0)
            checks += SafetyCheckResult(
                id = "interval_extend",
                name = "Interval Extend (+30s)",
                passed = afterExt != null,
                detail = "total_dur=${(afterExt?.totalDuration ?: engine.currentProgram().totalDuration).toInt()}s (${extDur}ms)",
                durationMs = extDur,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            // 3. Moving Pause -> measure dt_att_ms & dt_notify_paused_ms
            // Subscribe to engine.messages BEFORE calling pauseProgram so we measure the true
            // board STATE_NOTIFY paused latency rather than BleTreadmillEngine's optimistic update.
            updateStep("Testing moving Pause latency...")
            val (dtAtt, dtNotifyPaused, pausedMsg) = coroutineScope {
                val notifyDeferred = async(start = CoroutineStart.UNDISPATCHED) {
                    withTimeoutOrNull(stateWaitTimeoutMs) {
                        engine.messages.first { msg -> msg is ProgramMessage && msg.paused } as ProgramMessage
                    }
                }
                val pauseT0 = clockMs()
                engine.pauseProgram("pause")
                val attMs = elapsedSince(pauseT0)
                val notified = notifyDeferred.await()
                val notifyMs = elapsedSince(pauseT0)
                Triple(attMs, notifyMs, notified)
            }
            pauseAttMs = dtAtt
            pauseNotifyMs = dtNotifyPaused
            checks += SafetyCheckResult(
                id = "moving_pause",
                name = "Moving Pause Latency",
                passed = pausedMsg != null && pausedMsg.paused,
                detail = "dt_att=${dtAtt}ms, dt_notify_paused=${dtNotifyPaused}ms",
                durationMs = dtNotifyPaused,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            // Idempotent double-Pause (must stay paused)
            updateStep("Testing idempotent double-Pause...")
            val dblT0 = clockMs()
            val dblOutcome = runCatching { engine.pauseProgram("pause") }
            val dblDur = elapsedSince(dblT0)
            val dblAllowedError = dblOutcome.exceptionOrNull()?.let { isTypedSafetyRejection(it) } == true
            val stillPaused = engine.currentProgram().paused
            checks += SafetyCheckResult(
                id = "double_pause",
                name = "Idempotent Double-Pause",
                passed = (dblOutcome.isSuccess || dblAllowedError) && stillPaused,
                detail = "paused=$stillPaused, status=${if (dblOutcome.isSuccess) "ok" else describeRejection(dblOutcome.exceptionOrNull())}",
                durationMs = dblDur,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            // Resume (await board STATE_NOTIFY running && !paused)
            updateStep("Testing Resume...")
            val (resDur, resumedMsg) = coroutineScope {
                val notifyDeferred = async(start = CoroutineStart.UNDISPATCHED) {
                    withTimeoutOrNull(stateWaitTimeoutMs) {
                        engine.messages.first { msg ->
                            msg is ProgramMessage && msg.running && !msg.paused
                        } as ProgramMessage
                    }
                }
                val resT0 = clockMs()
                engine.pauseProgram("resume")
                val notified = notifyDeferred.await()
                elapsedSince(resT0) to notified
            }
            checks += SafetyCheckResult(
                id = "resume",
                name = "Resume From Pause",
                passed = resumedMsg != null && resumedMsg.running && !resumedMsg.paused,
                detail = "running=${resumedMsg?.running}, paused=${resumedMsg?.paused} (${resDur}ms)",
                durationMs = resDur,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            // EmergencyStop under concurrent BULK_STREAM read
            updateStep("Testing Emergency Stop under bulk read...")
            val estopResult = measureEmergencyStopUnderBulk()
            estopUnderBulkMs = estopResult.durationMs
            // Two things, two limits: the board must command zero promptly; the belt then winds
            // down, which takes seconds from walking speed and is reported, not raced.
            val windT0 = clockMs()
            val commanded = waitForStatus { it.emuSpeed == 0 }
            val atRest = withTimeoutOrNull(windDownTimeoutMs) { waitForStatusUntil(fresh = true) { it.beltAtRest() } }
            val windDownMs = elapsedSince(windT0)
            val estopOk = estopResult.passed && commanded != null && atRest != null
            checks += SafetyCheckResult(
                id = "estop_under_bulk",
                name = "Emergency Stop Under Bulk Read",
                passed = estopOk,
                detail = "${estopResult.detail}; commanded_zero=${commanded != null}; at_rest=${atRest != null}" +
                    (if (atRest != null) "; wind_down_ms=$windDownMs (from the end of the E-stop timing)" else ""),
                durationMs = estopResult.durationMs,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)

            // 4. Board BULK_STREAM(LogJson) cross-check (FlightRing mode transitions & fault == false)
            updateStep("Cross-checking board FlightRing...")
            val crossStart = clockMs()
            val postLog = engine.fetchLog(80)
            val crossDur = elapsedSince(crossStart)
            serverSafety = formatSafetyMap(postLog)
            flightTail = postLog.flight.takeLast(FLIGHT_TAIL_LIMIT)
            val postFault = extractBool(postLog, "fault") ?: false
            val hasModeTransitions = flightShowsModeChange(postLog.flight)
            checks += SafetyCheckResult(
                id = "flight_ring_crosscheck",
                name = "Board FlightRing & Fault Check",
                passed = !postFault && hasModeTransitions,
                detail = "fault=$postFault, flight_entries=${postLog.flight.size}, mode_transitions=$hasModeTransitions",
                durationMs = crossDur,
            )
            publishProgress(checks, buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs), serverSafety, flightTail)
        } catch (e: CancellationException) {
            errorMsg = "Cancelled"
            throw e
        } catch (t: Throwable) {
            errorMsg = t.message ?: t.javaClass.simpleName
            checks += SafetyCheckResult("belt_error", "Belt Test Error", false, errorMsg!!)
        } finally {
            // Unconditional safety teardown: ALWAYS command emergencyStop() and confirm belt at rest.
            withContext(NonCancellable) {
                if (beltCommanded || engine.connected.value) {
                    val stopStart = clockMs()
                    var estopSent = runCatching { engine.emergencyStop() }.isSuccess
                    if (!estopSent) {
                        delay(50L)
                        estopSent = runCatching { engine.emergencyStop() }.isSuccess
                    }
                    val restStatus = withTimeoutOrNull(windDownTimeoutMs) { waitForStatusUntil(fresh = true) { it.beltAtRest() } }
                        ?: engine.currentStatus()
                    val atRest = restStatus.beltAtRest()
                    val stopDur = elapsedSince(stopStart)
                    checks += SafetyCheckResult(
                        id = "finally_estop",
                        name = "Final Emergency Stop & Rest Check",
                        passed = estopSent && atRest,
                        detail = "estop_sent=$estopSent, emu_spd=${restStatus.emuSpeed}, bus_spd=${restStatus.speed ?: "unknown"}",
                        durationMs = stopDur,
                    )
                }

                val latency = buildBeltLatency(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs)
                val allPassed = errorMsg == null && checks.isNotEmpty() && checks.all { it.passed }
                flightRecorder?.recordBle(
                    "safety_suite_belt",
                    buildMap {
                        put("ok", allPassed)
                        put("passed", checks.count { it.passed })
                        put("total", checks.size)
                        put("transport", engine.transportLabel)
                        startToEmulateMs?.let { put("start_emulate_ms", it) }
                        pauseAttMs?.let { put("pause_att_ms", it) }
                        pauseNotifyMs?.let { put("pause_notify_ms", it) }
                        estopUnderBulkMs?.let { put("estop_ms", it) }
                        errorMsg?.let { put("err", it.take(120)) }
                    },
                )
                finishSuite(
                    suiteKind = SafetySuiteKind.BELT,
                    checks = checks,
                    latency = latency,
                    serverSafety = serverSafety,
                    flightTail = flightTail,
                    errorMessage = errorMsg ?: if (allPassed) null else "One or more belt safety checks failed",
                )
                runningGuard.set(false)
            }
        }

        return _uiState.value
    }

    // --- Internal helpers ---

    private data class PreemptOutcome(
        val passed: Boolean,
        val durationMs: Long,
        val detail: String,
    )

    private suspend fun measureEmergencyStopUnderBulk(): PreemptOutcome = coroutineScope {
        val bulk1 = async { runCatching { engine.fetchLog(40) } }
        val bulk2 = async { runCatching { engine.fetchLog(40) } }
        // Give the P2 bulk writes a brief head start so P0 actually contends/preempts.
        delay(10L)
        val t0 = clockMs()
        val estopRes = runCatching { engine.emergencyStop() }
        val dt = elapsedSince(t0)
        // Cleanly settle background bulk requests without blocking indefinitely.
        withTimeoutOrNull(stateWaitTimeoutMs) {
            bulk1.await()
            bulk2.await()
        }
        bulk1.cancel()
        bulk2.cancel()
        if (estopRes.isSuccess) {
            PreemptOutcome(
                passed = true,
                durationMs = dt,
                detail = "P0 emergencyStop completed in ${dt}ms under concurrent LogJson",
            )
        } else {
            PreemptOutcome(
                passed = false,
                durationMs = dt,
                detail = "P0 emergencyStop failed: ${estopRes.exceptionOrNull()?.message}",
            )
        }
    }

    private suspend fun waitForStatus(predicate: (StatusMessage) -> Boolean): StatusMessage? {
        val current = engine.currentStatus()
        if (predicate(current)) return current
        return withTimeoutOrNull(stateWaitTimeoutMs) {
            engine.messages.first { msg ->
                msg is StatusMessage && predicate(msg)
            } as StatusMessage
        } ?: engine.currentStatus().takeIf(predicate)
    }

    /**
     * Like [waitForStatus], without its own time limit: the caller bounds it. [fresh]: only a
     * report that arrives from now on counts, never the cached (possibly optimistic) status.
     */
    private suspend fun waitForStatusUntil(fresh: Boolean = false, predicate: (StatusMessage) -> Boolean): StatusMessage = coroutineScope {
        // Listen before looking, so a status that lands in between is not missed.
        val next = async(start = CoroutineStart.UNDISPATCHED) {
            engine.messages.first { msg -> msg is StatusMessage && predicate(msg) } as StatusMessage
        }
        (if (fresh) null else engine.currentStatus().takeIf(predicate))?.also { next.cancel() } ?: next.await()
    }

    private suspend fun waitForProgram(predicate: (ProgramMessage) -> Boolean): ProgramMessage? {
        val current = engine.currentProgram()
        if (predicate(current)) return current
        return withTimeoutOrNull(stateWaitTimeoutMs) {
            engine.messages.first { msg ->
                msg is ProgramMessage && predicate(msg)
            } as ProgramMessage
        } ?: engine.currentProgram().takeIf(predicate)
    }

    private fun buildBeltLatency(
        startToEmulateMs: Long?,
        pauseAttMs: Long?,
        pauseNotifyMs: Long?,
        estopUnderBulkMs: Long?,
    ): LatencySummary? {
        val samples = listOfNotNull(startToEmulateMs, pauseAttMs, pauseNotifyMs, estopUnderBulkMs).sorted()
        if (samples.isEmpty()) return null
        return LatencySummary(
            sampleCount = samples.size,
            p50Ms = percentile(samples, 0.50),
            p95Ms = percentile(samples, 0.95),
            maxMs = samples.last(),
            preemptMs = estopUnderBulkMs,
            startToEmulateMs = startToEmulateMs,
            pauseAttMs = pauseAttMs,
            pauseNotifyMs = pauseNotifyMs,
            estopUnderBulkMs = estopUnderBulkMs,
        )
    }

    private fun isTypedSafetyRejection(err: Throwable?): Boolean = when (err) {
        is BoardRefusalException -> err.code == 400 || err.code == 409
        is GattException -> err.attError != null
        else -> false
    }

    private fun describeRejection(err: Throwable?): String = when (err) {
        is BoardRefusalException -> "Rejected HTTP ${err.code}"
        is GattException -> {
            val att = err.attError
            if (att != null) {
                "Rejected ATT 0x${att.code.toString(16).uppercase()} (${att.name})"
            } else {
                "GATT error status=${err.status}: ${err.message}"
            }
        }
        null -> "No error"
        else -> "${err.javaClass.simpleName}: ${err.message}"
    }

    private fun formatSafetyMap(log: LogResponse): Map<String, String> =
        log.safety.entries.associate { (k, v) ->
            k to (if (v is JsonPrimitive) v.content else v.toString())
        }

    private fun extractBool(log: LogResponse, key: String): Boolean? {
        val elem = log.safety[key] as? JsonPrimitive ?: return null
        return elem.booleanOrNull
    }

    private fun extractInt(log: LogResponse, key: String): Int? {
        val elem = log.safety[key] as? JsonPrimitive ?: return null
        return elem.intOrNull
    }

    private fun percentile(sorted: List<Long>, p: Double): Long {
        if (sorted.isEmpty()) return 0L
        val idx = (ceil(p * sorted.size).toInt() - 1).coerceIn(0, sorted.lastIndex)
        return sorted[idx]
    }

    private fun elapsedSince(startMs: Long): Long = (clockMs() - startMs).coerceAtLeast(0L)

    private fun nextRawSeq(): Int = rawSeq.getAndIncrement() and 0xFF

    private fun updateStep(step: String) {
        _uiState.value = _uiState.value.copy(
            currentStep = step,
            transportLabel = engine.transportLabel,
        )
    }

    private fun publishProgress(
        checks: List<SafetyCheckResult>,
        latency: LatencySummary?,
        serverSafety: Map<String, String>,
        flightTail: List<String>,
    ) {
        _uiState.value = _uiState.value.copy(
            checks = checks.toList(),
            latencySummary = latency,
            serverSafety = serverSafety,
            flightRingTail = flightTail,
            transportLabel = engine.transportLabel,
        )
    }

    private fun updateState(
        status: SafetySuiteStatus,
        suiteKind: SafetySuiteKind,
        currentStep: String,
        checks: List<SafetyCheckResult>,
        latencySummary: LatencySummary?,
        serverSafety: Map<String, String>,
        flightRingTail: List<String>,
        errorMessage: String?,
    ) {
        _uiState.value = SafetySuiteUiState(
            status = status,
            suiteKind = suiteKind,
            currentStep = currentStep,
            checks = checks,
            latencySummary = latencySummary,
            serverSafety = serverSafety,
            flightRingTail = flightRingTail,
            transportLabel = engine.transportLabel,
            errorMessage = errorMessage,
        )
    }

    private fun finishSuite(
        suiteKind: SafetySuiteKind,
        checks: List<SafetyCheckResult>,
        latency: LatencySummary?,
        serverSafety: Map<String, String>,
        flightTail: List<String>,
        errorMessage: String?,
    ): SafetySuiteUiState {
        val allPassed = errorMessage == null && checks.isNotEmpty() && checks.all { it.passed }
        val finalState = SafetySuiteUiState(
            status = if (allPassed) SafetySuiteStatus.COMPLETED else SafetySuiteStatus.FAILED,
            suiteKind = suiteKind,
            currentStep = if (allPassed) {
                "Passed (${checks.count { it.passed }}/${checks.size} checks)"
            } else {
                errorMessage ?: "Failed (${checks.count { it.passed }}/${checks.size} passed)"
            },
            checks = checks.toList(),
            latencySummary = latency,
            serverSafety = serverSafety,
            flightRingTail = flightTail,
            transportLabel = engine.transportLabel,
            errorMessage = errorMessage,
        )
        _uiState.value = finalState
        return finalState
    }
}
