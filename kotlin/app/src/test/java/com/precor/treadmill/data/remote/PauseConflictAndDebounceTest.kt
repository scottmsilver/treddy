package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.SpeedRequest
import com.precor.treadmill.data.remote.models.StatusMessage
import com.precor.treadmill.ui.util.LeadingGuard
import com.precor.treadmill.ui.util.TrailingDebounce
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineExceptionHandler
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import retrofit2.HttpException
import retrofit2.Response
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy
import java.nio.file.Files
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.coroutines.Continuation

class PauseConflictAndDebounceTest {

    private fun runningProgram(
        paused: Boolean = false,
        running: Boolean = true,
        error: String? = null,
    ): ProgramMessage = ProgramMessage(
        program = Program(
            name = "40-Min Pyramid",
            manual = false,
            intervals = listOf(
                Interval("Warm-up", 300.0, 3.5, 1.0),
                Interval("Steady Jog", 600.0, 5.5, 1.5),
            ),
        ),
        running = running,
        paused = paused,
        completed = false,
        currentInterval = 1,
        intervalElapsed = 52.0,
        totalElapsed = 352.0,
        totalDuration = 900.0,
        error = error,
    )

    private fun statusMsg(
        emulate: Boolean = true,
        emuSpeed: Int = 35,
        physicalSpeed: Double? = emuSpeed / 10.0,
    ): StatusMessage = StatusMessage(
        proxy = !emulate,
        emulate = emulate,
        emuSpeed = emuSpeed,
        emuSpeedMph = emuSpeed / 10.0,
        emuIncline = 1.5,
        speed = physicalSpeed,
        incline = 1.5,
        treadmillConnected = true,
    )

    private fun http409(errorText: String): HttpException {
        val body = """{"ok":false,"error":"$errorText"}"""
            .toResponseBody("application/json".toMediaType())
        return HttpException(Response.error<Any>(409, body))
    }

    /**
     * Minimal suspending proxy for [TreadmillApi] supporting real coroutine suspension.
     */
    @Suppress("UNCHECKED_CAST")
    private fun fakeApi(
        onPause: suspend (String?) -> ProgramMessage = { runningProgram(paused = true) },
        onStop: suspend () -> ProgramMessage = { runningProgram(paused = false, running = false) },
        onSetSpeed: suspend (SpeedRequest) -> StatusMessage = { statusMsg(emulate = true, emuSpeed = (it.value * 10).toInt()) },
        onGetProgram: suspend () -> ProgramMessage = { runningProgram(paused = true) },
        onGetStatus: suspend () -> StatusMessage = { statusMsg(emulate = true, emuSpeed = 0) },
    ): TreadmillApi {
        return Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, args ->
            val cont = args?.lastOrNull() as? Continuation<Any?> ?: return@newProxyInstance null
            val block: suspend () -> Any? = when (method.name) {
                "pauseProgram" -> {
                    val action = if (args.size >= 2) args[0] as? String else null
                    ({ onPause(action) })
                }
                "stopProgram" -> ({ onStop() })
                "setSpeed" -> ({ onSetSpeed(args[0] as SpeedRequest) })
                "getProgram" -> ({ onGetProgram() })
                "getStatus" -> ({ onGetStatus() })
                else -> error("Unexpected TreadmillApi call: ${method.name}")
            }
            val invokeSuspend = block as Function1<Continuation<Any?>, Any?>
            invokeSuspend.invoke(cont)
        } as TreadmillApi
    }

    @Test
    fun repeatedPauseTapsDuringStall_neverQueueSecondToggleOrResumeBelt() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val clock = AtomicLong(10_000L)
            val pauseCalls = AtomicInteger(0)
            val pauseActions = CopyOnWriteArrayList<String?>()
            val speedZeroCalls = AtomicInteger(0)
            val pauseGate = CompletableDeferred<ProgramMessage>()
            val currentPgm = AtomicReference(runningProgram(paused = false))
            val updatedPrograms = CopyOnWriteArrayList<ProgramMessage>()
            val toasts = CopyOnWriteArrayList<String>()

            val api = fakeApi(
                onPause = { action ->
                    pauseCalls.incrementAndGet()
                    pauseActions.add(action)
                    pauseGate.await()
                },
                onSetSpeed = { req ->
                    if (req.value == 0.0) speedZeroCalls.incrementAndGet()
                    statusMsg(emulate = true, emuSpeed = 0)
                },
            )

            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { currentPgm.get() },
                isBeltCommandingMotion = { !currentPgm.get().paused && currentPgm.get().running },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = {
                    currentPgm.set(it)
                    updatedPrograms.add(it)
                },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = { toasts.add(it) },
                clockMs = { clock.get() },
            )

            controller.requestPause(fromRedStopButton = false)
            repeat(11) {
                clock.addAndGet(200L)
                controller.requestPause(fromRedStopButton = false)
            }
            delay(80)

            assertEquals("Must send ONLY ONE pauseProgram() while stalled", 1, pauseCalls.get())
            assertEquals(listOf("pause"), pauseActions.toList())
            assertEquals("Second tap after >= 400ms fires parallel idempotent speed=0 backup once", 1, speedZeroCalls.get())

            pauseGate.complete(runningProgram(paused = true))
            val deadline = System.currentTimeMillis() + 2_000L
            while (updatedPrograms.isEmpty() && System.currentTimeMillis() < deadline) delay(10)

            assertTrue("Program must immediately flip to paused=true", currentPgm.get().paused)
            assertEquals("Still only ONE pauseProgram() call", 1, pauseCalls.get())
            assertTrue("No error toast on clean pause: $toasts", toasts.isEmpty())

            // Descending finger tapping RESUME 100ms after button flips must be blocked by post-pause guard!
            clock.addAndGet(100L)
            controller.requestResume()
            delay(50)
            assertEquals("Post-pause anti-bounce guard must block accidental RESUME", 1, pauseCalls.get())
            assertTrue("Program must remain paused", currentPgm.get().paused)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun redStopTapWhilePauseStalled_firesParallelMotionZeroWithoutSecondToggle() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val clock = AtomicLong(1_000L)
            val pauseCalls = AtomicInteger(0)
            val speedZeroCalls = AtomicInteger(0)
            val pauseGate = CompletableDeferred<ProgramMessage>()
            val currentPgm = AtomicReference(runningProgram(paused = false))

            val api = fakeApi(
                onPause = {
                    pauseCalls.incrementAndGet()
                    pauseGate.await()
                },
                onSetSpeed = { req ->
                    if (req.value == 0.0) speedZeroCalls.incrementAndGet()
                    statusMsg(emulate = true, emuSpeed = 0)
                },
            )

            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { currentPgm.get() },
                isBeltCommandingMotion = { true },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { currentPgm.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
                clockMs = { clock.get() },
            )

            controller.requestPause(fromRedStopButton = false)
            clock.addAndGet(150L)
            controller.requestPause(fromRedStopButton = true)

            val deadline = System.currentTimeMillis() + 2_000L
            while (speedZeroCalls.get() == 0 && System.currentTimeMillis() < deadline) delay(10)

            assertEquals("Must NOT send a second pauseProgram()", 1, pauseCalls.get())
            assertEquals("Red STOP while pause in-flight must immediately fire parallel speed=0", 1, speedZeroCalls.get())

            pauseGate.complete(runningProgram(paused = true))
            delay(50)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun pauseWhileResumeInFlight_cancelsResumeAndUnconditionallyHardStops() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val resumeStarted = CompletableDeferred<Unit>()
            val resumeGate = CompletableDeferred<ProgramMessage>()
            val stopCalls = AtomicInteger(0)
            val currentPgm = AtomicReference(runningProgram(paused = true))

            val api = fakeApi(
                onPause = { action ->
                    assertEquals("resume", action)
                    resumeStarted.complete(Unit)
                    resumeGate.await()
                },
                onStop = {
                    stopCalls.incrementAndGet()
                    runningProgram(paused = false, running = false)
                },
            )

            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { currentPgm.get() },
                isBeltCommandingMotion = { false }, // cached state still looks paused & stationary!
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { currentPgm.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
            )

            controller.requestResume()
            resumeStarted.await()

            // User immediately hits Pause/Stop before resume response returns -> MUST hard-stop!
            controller.requestPause(fromRedStopButton = true)

            val deadline = System.currentTimeMillis() + 2_000L
            while (stopCalls.get() == 0 && System.currentTimeMillis() < deadline) delay(10)

            assertEquals("Cancelling an active Resume must unconditionally call stopProgram()", 1, stopCalls.get())
            assertFalse("Program must end stopped", currentPgm.get().running)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun pause409WhileBeltMoving_failsSafeToIdempotentStopProgramAndSpeedZero() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val stopCalls = AtomicInteger(0)
            val zeroCalls = AtomicInteger(0)
            val optimisticZeroed = AtomicInteger(0)
            val toasts = CopyOnWriteArrayList<String>()
            val conflicts = CopyOnWriteArrayList<String>()
            val currentPgm = AtomicReference(runningProgram(paused = false))

            val api = fakeApi(
                onPause = { throw http409("belt is owned by another control surface") },
                onStop = {
                    stopCalls.incrementAndGet()
                    throw IOException("STOP_LANE socket reset")
                },
                onSetSpeed = { req ->
                    if (req.value == 0.0) zeroCalls.incrementAndGet()
                    statusMsg(emulate = true, emuSpeed = 0)
                },
                onGetProgram = { runningProgram(paused = false, running = false) },
            )

            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { currentPgm.get() },
                isBeltCommandingMotion = { true },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { currentPgm.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = { optimisticZeroed.incrementAndGet() },
                onToast = { toasts.add(it) },
                onUnexpectedConflict = { conflicts.add(it) },
            )

            controller.requestPause(fromRedStopButton = false)

            val deadline = System.currentTimeMillis() + 2_000L
            while (zeroCalls.get() == 0 && System.currentTimeMillis() < deadline) delay(10)
            delay(50)

            assertEquals("Non-safety-paused 409 must fail safe to stopProgram()", 1, stopCalls.get())
            assertEquals("When stopProgram() fails, must also fail safe to MOTION_LANE setSpeed(0.0)", 1, zeroCalls.get())
            assertEquals(1, optimisticZeroed.get())
            assertFalse("Program must be stopped", currentPgm.get().running)
            assertEquals(listOf("Belt stopped"), toasts.toList())
            assertTrue("Conflict callback must fire for board snapshot", conflicts.any { "pause_409" in it })
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun pause409SafetyPaused_failsClosedOnMovingOrUnknownStatus_andSuppressesToastAtRest() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            // Case A: Belt is genuinely at 0 mph (both emulate and physical speed 0)
            val stopCallsA = AtomicInteger(0)
            val toastsA = CopyOnWriteArrayList<String>()
            val pgmA = AtomicReference(runningProgram(paused = false))
            val apiA = fakeApi(
                onPause = { throw http409("program executor is safety-paused") },
                onStop = { stopCallsA.incrementAndGet(); runningProgram(paused = false, running = false) },
                onGetProgram = { runningProgram(paused = false, running = true) },
                onGetStatus = { statusMsg(emulate = false, emuSpeed = 0, physicalSpeed = 0.0) },
            )
            val ctrlA = PauseResumeController(
                scope = scope,
                api = apiA,
                currentProgram = { pgmA.get() },
                isBeltCommandingMotion = { false },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { pgmA.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = { toastsA.add(it) },
            )
            ctrlA.requestPause()
            val deadlineA = System.currentTimeMillis() + 2_000L
            while (!pgmA.get().paused && System.currentTimeMillis() < deadlineA) delay(10)
            assertTrue("Should settle to paused=true immediately", pgmA.get().paused)
            assertEquals("Should not hard-stop an already-stopped safety-paused run", 0, stopCallsA.get())
            assertTrue("Should suppress false error toast: $toastsA", toastsA.isEmpty())

            // Case B: Proxy mode but physical speed > 0.05 (belt coasting/console-driven) -> MUST hard-stop!
            val stopCallsB = AtomicInteger(0)
            val pgmB = AtomicReference(runningProgram(paused = false))
            val apiB = fakeApi(
                onPause = { throw http409("program executor is safety-paused") },
                onStop = { stopCallsB.incrementAndGet(); runningProgram(paused = false, running = false) },
                onGetProgram = { runningProgram(paused = false, running = true) },
                onGetStatus = { statusMsg(emulate = false, emuSpeed = 0, physicalSpeed = 4.2) },
            )
            val ctrlB = PauseResumeController(
                scope = scope,
                api = apiB,
                currentProgram = { pgmB.get() },
                isBeltCommandingMotion = { false },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { pgmB.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
            )
            ctrlB.requestPause()
            val deadlineB = System.currentTimeMillis() + 2_000L
            while (stopCallsB.get() == 0 && System.currentTimeMillis() < deadlineB) delay(10)
            assertEquals("Must fail safe when physical speed > 0.05", 1, stopCallsB.get())

            // Case C: getStatus() throws (status unknown) -> MUST fail closed to stopProgram()!
            val stopCallsC = AtomicInteger(0)
            val pgmC = AtomicReference(runningProgram(paused = false))
            val apiC = fakeApi(
                onPause = { throw http409("program executor is safety-paused") },
                onStop = { stopCallsC.incrementAndGet(); runningProgram(paused = false, running = false) },
                onGetProgram = { runningProgram(paused = false, running = true) },
                onGetStatus = { throw IOException("status timeout") },
            )
            val ctrlC = PauseResumeController(
                scope = scope,
                api = apiC,
                currentProgram = { pgmC.get() },
                isBeltCommandingMotion = { false },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { pgmC.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
            )
            ctrlC.requestPause()
            val deadlineC = System.currentTimeMillis() + 2_000L
            while (stopCallsC.get() == 0 && System.currentTimeMillis() < deadlineC) delay(10)
            assertEquals("Must fail closed to stopProgram() when getStatus fails", 1, stopCallsC.get())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun resumeErrorsNeverLeakRawFirmwareJargonInToasts() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val toasts = CopyOnWriteArrayList<String>()
            val currentPgm = AtomicReference(runningProgram(paused = true))
            val api = fakeApi(
                onPause = { throw http409("control generation exhausted") },
            )
            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { currentPgm.get() },
                isBeltCommandingMotion = { false },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { currentPgm.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = { toasts.add(it) },
            )
            controller.requestResume()
            val deadline = System.currentTimeMillis() + 2_000L
            while (toasts.isEmpty() && System.currentTimeMillis() < deadline) delay(10)

            assertEquals(listOf("Couldn't resume workout"), toasts.toList())
            assertFalse("Raw firmware text must never appear in toast", toasts.first().contains("generation"))
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun voicePause_respectsPauseCommandGate_andFailsClosedOnSafetyPaused409() = runBlocking {
        val gate = PauseCommandGate()
        gate.acquire()
        val pauseCalls = AtomicInteger(0)
        val stopCalls = AtomicInteger(0)
        val api = fakeApi(
            onPause = {
                pauseCalls.incrementAndGet()
                runningProgram(paused = true)
            },
            onStop = {
                stopCalls.incrementAndGet()
                runningProgram(paused = false, running = false)
            },
        )
        val execWithGate = TreadmillToolExecutor(
            api = api,
            liveProgramProvider = { runningProgram(paused = false) },
            pauseCommandGate = gate,
        )
        val res1 = execWithGate.executeTyped("pause_program", emptyMap())
        assertTrue(res1.succeeded)
        assertEquals("Must NOT send concurrent pause while touch pause is in flight", 0, pauseCalls.get())
        assertEquals("Must call idempotent stopProgram() when touch pause is in flight", 1, stopCalls.get())
        gate.release()

        // Safety-paused 409 with getStatus() throwing -> fail closed to stopProgram()
        val stopCalls2 = AtomicInteger(0)
        val api2 = fakeApi(
            onPause = { throw http409("program executor is safety-paused") },
            onGetStatus = { throw IOException("timeout") },
            onStop = {
                stopCalls2.incrementAndGet()
                runningProgram(paused = false, running = false)
            },
        )
        val execFailClosed = TreadmillToolExecutor(
            api = api2,
            liveProgramProvider = { runningProgram(paused = false) },
        )
        val res2 = execFailClosed.executeTyped("pause_program", emptyMap())
        assertTrue(res2.succeeded)
        assertEquals("Voice handlePause must fail closed to stopProgram() when status is null", 1, stopCalls2.get())
    }

    @Test
    fun trailingDebounce_coalescesRapidTaps_preservesEpochOnCancel_andPropagatesExceptions() = runBlocking {
        val caughtErrors = CopyOnWriteArrayList<Throwable>()
        val handler = CoroutineExceptionHandler { _, throwable -> caughtErrors.add(throwable) }
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default + handler)
        try {
            val started = CopyOnWriteArrayList<Int>()
            val completed = CopyOnWriteArrayList<Int>()
            val cancelledCount = AtomicInteger(0)
            val firstStarted = CompletableDeferred<Unit>()
            val releaseFirst = CompletableDeferred<Unit>()

            val debounce = TrailingDebounce<Int>(delayMs = 50L, scope = scope) { value ->
                started.add(value)
                try {
                    if (value == 1) {
                        firstStarted.complete(Unit)
                        releaseFirst.await()
                    }
                    completed.add(value)
                } catch (e: CancellationException) {
                    cancelledCount.incrementAndGet()
                    throw e
                }
            }

            debounce.invoke(1)
            firstStarted.await()
            debounce.invoke(2)
            debounce.invoke(3)
            debounce.invoke(4)
            delay(80)
            assertEquals("In-flight HTTP call must NOT be cancelled by newer taps", 0, cancelledCount.get())
            assertEquals(listOf(1), started.toList())

            releaseFirst.complete(Unit)
            val deadline = System.currentTimeMillis() + 2_000L
            while (completed.size < 2 && System.currentTimeMillis() < deadline) delay(10)

            assertEquals(listOf(1, 4), started.toList())
            assertEquals(listOf(1, 4), completed.toList())

            // Exception propagation: must NOT be swallowed by finally, and debounce must remain usable after
            val afterError = CompletableDeferred<Int>()
            val throwingDebounce = TrailingDebounce<Int>(delayMs = 20L, scope = scope) { v ->
                if (v == 99) throw IllegalStateException("boom")
                afterError.complete(v)
            }
            throwingDebounce.invoke(99)
            val errDeadline = System.currentTimeMillis() + 2_000L
            while (caughtErrors.isEmpty() && System.currentTimeMillis() < errDeadline) delay(10)
            assertTrue("Runtime exception must not be swallowed", caughtErrors.any { it is IllegalStateException })

            throwingDebounce.invoke(100)
            assertEquals(100, afterError.await())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun flightRecorder_persistsCompactV2JsonlAndGzipRotatesArchives() = runBlocking {
        val tempDir = Files.createTempDirectory("flight-recorder-test").toFile()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val clock = AtomicLong(1_000L)
            val recorder = FlightRecorder(
                logDir = tempDir,
                maxFileBytes = 768L,
                maxArchives = 4,
                clockMs = { clock.addAndGet(10L) },
                wallTimeIso = { "2026-12-13T17:51:24Z" },
                logSink = {},
                scope = scope,
            )
            recorder.recordUi("pause_button", mapOf("running" to true, "paused" to false))
            recorder.recordHttp(
                lane = "STOP",
                method = "POST",
                path = "/api/program/pause",
                query = "action=pause",
                code = 409,
                totalMs = 4479L,
                connReused = false,
                connectMs = 210L,
                tlsMs = 3980L,
                errorSnippet = """{"ok":false,"error":"program executor is safety-paused"}""",
            )
            recorder.recordHttp(
                lane = "REST",
                method = "POST",
                path = "/api/speed",
                query = null,
                code = 200,
                totalMs = 18L,
                connReused = true,
                connectMs = 0L,
                tlsMs = 0L,
            )
            recorder.recordBoardSnapshot(
                trigger = "pause_409",
                safety = mapOf("mode" to JsonPrimitive("proxy")),
                criticalEvents = listOf("#12:emergency:console_takeover"),
                recentEvents = listOf("#11:cmd:spd=55,inc=3"),
                tailLines = listOf("takeover:speed=55"),
                flight = listOf("1#120:m:em>px:0", "2#121:tk:spd:55"),
            )
            // Write enough compact edges to force >= 2 gzip rotations
            repeat(60) { idx ->
                recorder.recordWsStatusEdge(mapOf("es" to idx, "em" to 1))
            }
            recorder.flushForTest()

            val active = File(tempDir, FlightRecorder.ACTIVE_FILENAME)
            val gz1 = FlightRecorder.archiveFile(tempDir, 1)
            val gz2 = FlightRecorder.archiveFile(tempDir, 2)
            assertTrue("Active flight_recorder.jsonl must exist", active.exists() && active.length() > 0L)
            assertTrue("First gzipped archive .1.jsonl.gz must exist", gz1.exists() && gz1.length() > 0L)
            assertTrue("Second gzipped archive .2.jsonl.gz must exist", gz2.exists() && gz2.length() > 0L)

            val allLines = FlightRecorder.readAllLines(tempDir, maxArchives = 4)
            assertTrue("Must recover all archived + active lines", allLines.size >= 64)

            val totalRawBytes = allLines.sumOf { it.length + 1 }.toLong()
            val totalCompressedOnDisk = active.length() + (1..4).sumOf { idx ->
                FlightRecorder.archiveFile(tempDir, idx).takeIf { it.exists() }?.length() ?: 0L
            }
            assertTrue(
                "Gzipped archives must compress meaningfully (raw=$totalRawBytes, disk=$totalCompressedOnDisk)",
                totalCompressedOnDisk < totalRawBytes,
            )

            // Every line must parse as valid JSON with compact v2 schema
            val parsed = allLines.map { Json.parseToJsonElement(it).jsonObject }
            val headers = parsed.filter { it["v"]?.jsonPrimitive?.content == "2" }
            assertTrue("Each rotated file must start with a v2 anchor header", headers.size >= 3)
            assertTrue(parsed.any { it["c"]?.jsonPrimitive?.content == "u" && it["e"]?.jsonPrimitive?.content == "pause_button" })
            assertTrue(
                parsed.any {
                    it["c"]?.jsonPrimitive?.content == "h" &&
                        it["e"]?.jsonPrimitive?.content == "POST program/pause?action=pause" &&
                        it["st"]?.jsonPrimitive?.content == "409"
                },
            )
            // Reused HTTP line should be ultra-compact (< 80 bytes) and omit connect/tls ms
            val reusedHttpLine = allLines.first { it.contains("POST speed") }
            assertTrue("Reused HTTP line should be < 80 bytes, got ${reusedHttpLine.length}: $reusedHttpLine", reusedHttpLine.length < 80)
            assertTrue(
                parsed.any {
                    it["c"]?.jsonPrimitive?.content == "b" &&
                        it["fl"] != null
                },
            )
        } finally {
            scope.cancel()
            tempDir.deleteRecursively()
        }
    }

    @Test
    fun flightRecorder_reanchorsWhenAppendingAfterRestart() = runBlocking {
        val tempDir = Files.createTempDirectory("flight-recorder-restart-test").toFile()
        val scope1 = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val scope2 = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val clock1 = AtomicLong(50_000L)
            val r1 = FlightRecorder(
                logDir = tempDir,
                clockMs = { clock1.addAndGet(100L) },
                wallTimeIso = { "2026-12-13T17:51:24Z" },
                logSink = {},
                scope = scope1,
            )
            r1.recordUi("first_boot_tap")
            r1.flushForTest()

            // Simulate app restart with a fresh monotonic clock
            val clock2 = AtomicLong(1_000L)
            val r2 = FlightRecorder(
                logDir = tempDir,
                clockMs = { clock2.addAndGet(50L) },
                wallTimeIso = { "2026-12-13T18:00:00Z" },
                logSink = {},
                scope = scope2,
            )
            r2.recordUi("second_boot_tap")
            r2.flushForTest()

            val parsed = FlightRecorder.readAllLines(tempDir).map { Json.parseToJsonElement(it).jsonObject }
            val headers = parsed.filter { it["v"]?.jsonPrimitive?.content == "2" }
            assertEquals("Restart append must write a second anchor header", 2, headers.size)
            assertTrue(parsed.any { it["e"]?.jsonPrimitive?.content == "first_boot_tap" })
            assertTrue(parsed.any { it["e"]?.jsonPrimitive?.content == "second_boot_tap" })
        } finally {
            scope1.cancel()
            scope2.cancel()
            tempDir.deleteRecursively()
        }
    }

    @Test
    fun leadingGuard_blocksConcurrentCallsWhileInFlightAndDuringCooldown() = runBlocking {
        val clock = AtomicLong(1_000L)
        val guard = LeadingGuard(delayMs = 300L, clockMs = { clock.get() })
        val gate = CompletableDeferred<Unit>()
        val started = CompletableDeferred<Unit>()
        val executions = AtomicInteger(0)

        val first = async {
            guard.tryExecuteSuspend {
                executions.incrementAndGet()
                started.complete(Unit)
                gate.await()
            }
        }
        started.await()

        clock.addAndGet(1_000L)
        val duringInFlight = guard.tryExecuteSuspend { executions.incrementAndGet() }
        assertFalse("LeadingGuard must reject calls while previous suspend action is still in flight", duringInFlight)

        gate.complete(Unit)
        assertTrue(first.await())
        assertEquals(1, executions.get())

        clock.addAndGet(100L)
        assertFalse("LeadingGuard must enforce post-completion cooldown", guard.tryExecuteSuspend { executions.incrementAndGet() })

        clock.addAndGet(250L)
        assertTrue("LeadingGuard must allow next call after cooldown", guard.tryExecuteSuspend { executions.incrementAndGet() })
        assertEquals(2, executions.get())
    }

    @Test
    fun deviceConnectionActivityTracker_tracksInFlightAndIdleTime() {
        val clock = AtomicLong(5_000L)
        val tracker = DeviceConnectionActivityTracker(clockMs = { clock.get() })

        assertEquals(0, tracker.inFlightCount())
        assertTrue(tracker.shouldWarmNow(minIdleMs = 18_000L))

        tracker.onCallStart()
        assertEquals(1, tracker.inFlightCount())
        clock.addAndGet(25_000L)
        assertFalse("Never ping while a real HTTP call is in flight", tracker.shouldWarmNow(18_000L))

        tracker.onCallEnd()
        assertEquals(0, tracker.inFlightCount())
        assertFalse("Just finished a call — socket is fresh", tracker.shouldWarmNow(18_000L))

        clock.addAndGet(18_000L)
        assertTrue("Idle >= 18s with no in-flight calls — warm the pooled socket", tracker.shouldWarmNow(18_000L))
    }

    @Test
    fun pauseResumeController_concurrentTapsFromMultipleDispatchersRemainSingleFlight() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val pauseCalls = AtomicInteger(0)
            val gate = CompletableDeferred<ProgramMessage>()
            val currentPgm = AtomicReference(runningProgram(paused = false))
            val api = fakeApi(
                onPause = {
                    pauseCalls.incrementAndGet()
                    gate.await()
                },
            )
            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { currentPgm.get() },
                isBeltCommandingMotion = { true },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { currentPgm.set(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
            )
            (1..20).map { async(Dispatchers.Default) { controller.requestPause() } }.awaitAll()
            delay(50)
            assertEquals("Concurrent taps must collapse to exactly 1 in-flight pauseProgram()", 1, pauseCalls.get())
            gate.complete(runningProgram(paused = true))
            delay(50)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun manualBeltMoving_withOnTripStopZeroingEmuSpeed_stillSendsHardStop() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val emuSpeed = AtomicInteger(35)
            val stopCalls = AtomicInteger(0)
            val api = fakeApi(
                onStop = {
                    stopCalls.incrementAndGet()
                    runningProgram(paused = false, running = false)
                },
            )
            val controller = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { runningProgram(paused = false, running = false) },
                isBeltCommandingMotion = { emuSpeed.get() > 0 },
                onTripStop = { emuSpeed.set(0) }, // mirrors TreadmillViewModel.onTripStop!
                onClearTimelineForHardStop = {},
                onProgramUpdated = {},
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
            )
            controller.requestPause(fromRedStopButton = true)
            val deadline = System.currentTimeMillis() + 2_000L
            while (stopCalls.get() == 0 && System.currentTimeMillis() < deadline) delay(10)
            assertEquals("Manual belt moving before onTripStop() MUST still send stopProgram()", 1, stopCalls.get())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun voiceResumeChecksStaleAfterGetProgram_andVoiceStopDoesNotSkipDuringTouchResume() = runBlocking {
        // 1. handleResume rechecks isStale() after getProgram() returns
        var stale = false
        val pauseCalls = AtomicInteger(0)
        val api1 = fakeApi(
            onGetProgram = {
                stale = true // StopFence tripped while getProgram() was in flight!
                runningProgram(paused = true, running = true)
            },
            onPause = {
                pauseCalls.incrementAndGet()
                runningProgram(paused = false, running = true)
            },
        )
        val exec1 = TreadmillToolExecutor(api = api1)
        val res1 = exec1.executeTyped("resume_program", emptyMap(), isStale = { stale })
        assertFalse("Stale resume must be refused", res1.succeeded)
        assertEquals("Stale resume must NOT call pauseProgram(resume)", 0, pauseCalls.get())

        // 2. Voice stop/pause while touch Resume is in flight MUST hard-stop despite cached pausedAtRest=true
        val gate = PauseCommandGate()
        gate.acquireResume()
        val stopCalls = AtomicInteger(0)
        val api2 = fakeApi(
            onStop = {
                stopCalls.incrementAndGet()
                runningProgram(paused = false, running = false)
            },
        )
        val exec2 = TreadmillToolExecutor(
            api = api2,
            isProgramPausedAtRest = { true },
            pauseCommandGate = gate,
        )
        val res2 = exec2.executeTyped("stop_treadmill", emptyMap())
        assertTrue(res2.succeeded)
        assertEquals("Voice stop during in-flight touch Resume must hard-stop", 1, stopCalls.get())
        gate.releaseResume()

        // 3. FlightRecorder redacts Bearer/AIza/auth_tokens secrets
        val redacted = FlightRecorder.redactSecrets("Bearer tok123 AIzaSyAbCdEfGhIjKlMnOp auth_tokens/abc123")
        assertFalse(redacted.contains("tok123"))
        assertFalse(redacted.contains("AIzaSy"))
        assertFalse(redacted.contains("abc123"))
    }
}
