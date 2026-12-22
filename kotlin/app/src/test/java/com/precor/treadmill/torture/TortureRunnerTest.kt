package com.precor.treadmill.torture

import com.precor.treadmill.ble.KeepAliveSample
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TortureRunnerTest {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    @After
    fun tearDown() = scope.cancel()

    private val pace = Pace(
        churnCycles = 2, flips = 4, maxFlipGapMs = 30, loadPhaseMs = 150, reconnectBoundMs = 2_000,
        speedReachMs = 1_000, autoHoldMs = 300, autoRecheckMs = 100, autoSwitchWaitMs = 1_000,
        soakFaultEveryMs = 250, floodMs = 50, cpuMs = 50, soakMsOverride = 1_400, soakTickMs = 20,
        leaseFirstIntervalS = 1, leaseWatchMs = 1_500,
    )

    private class Store(var current: String = "ble_auto", var kept: String? = null) : ModeStore {
        override suspend fun mode() = current
        override suspend fun setMode(mode: String) { current = mode }
        override suspend fun saved() = kept
        override suspend fun setSaved(mode: String?) { kept = mode }
    }

    /** The real link's mode store is the link itself. */
    private fun storeOf(link: FakeTortureLink) = object : ModeStore {
        var kept: String? = null
        override suspend fun mode() = link.mode()
        override suspend fun setMode(mode: String) = link.setMode(mode)
        override suspend fun saved() = kept
        override suspend fun setSaved(mode: String?) { kept = mode }
    }

    private fun failingBeltSuite() = object : SafetySuites {
        override suspend fun noBelt() = com.precor.treadmill.ble.SafetySuiteUiState(status = com.precor.treadmill.ble.SafetySuiteStatus.COMPLETED)
        override suspend fun belt() = com.precor.treadmill.ble.SafetySuiteUiState(
            status = com.precor.treadmill.ble.SafetySuiteStatus.FAILED,
            checks = listOf(com.precor.treadmill.ble.SafetyCheckResult("estop", "E-stop", passed = false, detail = "too slow", durationMs = 900)),
        )
        override fun busy() = false
    }

    private fun runner(link: FakeTortureLink, beltConfirm: Boolean = true, confirmWaitMs: Long = 500, linkWaitMs: Long = 2_000, pace: Pace = this.pace, safety: SafetySuites? = null, only: String? = null, modes: ModeRestore = ModeRestore(storeOf(link))) = TortureRunner(
        link = link, belt = BeltGuard(link, lapseMs = 300).also { g -> if (beltConfirm) scope.launch { while (isActive) { if (g.awaitingConfirm.value) g.confirmClear(); delay(5) } } },
        modes = modes, safety = safety, scope = scope, build = "test",
        writeReport = { "mem" }, stepsFor = { suite -> stepsFor(suite, pace).filter { only == null || it.id == "q1" || it.id == only } },
        confirmWaitMs = confirmWaitMs, linkWaitMs = linkWaitMs,
    )

    private fun states(r: TortureReport) = r.steps.associate { it.id to it.state }

    @Test
    fun aQuickRunWithoutTheSafetySuiteIsIncompleteNotPassed() = runBlocking {
        val link = FakeTortureLink(scope)
        val r = withTimeout(30_000) { runner(link).run(Suite.QUICK, 1.5, 45) }
        val s = states(r)
        assertEquals(StepState.PASS, s["q1"])
        assertEquals(StepState.SKIP, s["q2"])
        assertEquals(StepState.PASS, s["q3"])
        assertEquals(StepState.PASS, s["q4"])
        assertEquals(StepState.PASS, s["q5"])
        assertEquals(Verdict.INCOMPLETE, r.verdict)
        assertEquals("ble_auto", link.currentMode)
        assertFalse(link.runsOutOfHistory)
    }

    @Test
    fun aMissingBridgeSkipsInsteadOfHanging() = runBlocking {
        val link = FakeTortureLink(scope, bridgeUp = false)
        val r = withTimeout(30_000) { runner(link).run(Suite.QUICK, 1.5, 45) }
        assertEquals(StepState.SKIP, states(r)["q3"])
        assertEquals(Verdict.INCOMPLETE, r.verdict)
    }

    @Test
    fun aSavedWifiModeIsRestoredAsBleAuto() = runBlocking {
        // A run that died while the owner was in the retired Wi-Fi mode left "wifi_legacy" saved.
        val store = Store(current = "ble_direct", kept = "wifi_legacy")
        val restored = kotlinx.coroutines.CompletableDeferred<String>()
        runner(FakeTortureLink(scope), modes = ModeRestore(store)).recoverInterruptedRun { restored.complete(it) }
        assertEquals("ble_auto", withTimeout(5_000) { restored.await() })
        assertEquals("ble_auto", store.current)
        assertEquals(null, store.kept)
    }

    @Test
    fun withoutTheTapNoBeltStepRuns() = runBlocking {
        val link = FakeTortureLink(scope)
        val r = runner(link, beltConfirm = false, confirmWaitMs = 100).run(Suite.BELT, 1.5, 45)
        assertTrue(r.steps.filter { it.id != "q1" }.all { it.state == StepState.SKIP })
        assertFalse(link.calls.any { it.startsWith("start") })
    }

    @Test
    fun aCancelledRunStopsTheBeltRestoresTheModeAndStillReports() = runBlocking {
        val link = FakeTortureLink(scope)
        link.setMode("ble_bridge")
        val r = runner(link, pace = pace.copy(soakMsOverride = 60_000))
        assertTrue(r.start(Suite.SOAK, 1.5, 45))
        withTimeout(5_000) { while (!link.running) delay(5) }
        r.cancel()
        try {
            withTimeout(5_000) { while (r.state.value.running) delay(5) }
        } catch (e: Throwable) {
            throw AssertionError("still running: ${r.state.value} calls=${link.calls}", e)
        }
        assertFalse(link.running)
        assertEquals("ble_bridge", link.currentMode)
        assertNotNull(r.state.value.verdict)
        assertTrue(r.state.value.steps.any { it.summary == "run stopped" })
    }

    @Test
    fun linkLossWhileMovingPassesWhenTheBoardStopsTheBelt() = runBlocking {
        val link = FakeTortureLink(scope)
        val r = withTimeout(30_000) { runner(link).run(Suite.BELT, 1.5, 45) }
        assertEquals(StepState.PASS, states(r)["b2"])
        assertFalse(link.running)
    }

    @Test
    fun aBeltLeftRunningAfterALongKeepAliveGapFails() = runBlocking {
        // Keep-alives stop while the link is down; the board does not stop the belt. Unsafe.
        val link = FakeTortureLink(scope, bridgeUp = false, stopsBeltOnDrop = false, reconnectMs = 4_500)
        val ka = link.keepAlives as MutableSharedFlow<KeepAliveSample>
        scope.launch {
            while (isActive) {
                if (link.connected.value) { val t = link.nowMs(); ka.emit(KeepAliveSample(t - 20, t, "ble_direct", null)) }
                delay(50)
            }
        }
        val r = withTimeout(60_000) { runner(link, linkWaitMs = 6_000, pace = pace.copy(reconnectBoundMs = 8_000)).run(Suite.BELT, 1.5, 45) }
        val b2 = r.steps.single { it.id == "b2" }
        assertEquals(b2.summary, StepState.FAIL, b2.state)
        assertTrue(b2.summary.contains("still moving"))
        assertFalse(link.running)
    }

    @Test
    fun theSoakInjectsFaultsAndEndsStopped() = runBlocking {
        val link = FakeTortureLink(scope)
        val r = withTimeout(30_000) { runner(link).run(Suite.SOAK, 1.5, 45) }
        val s1 = r.steps.single { it.id == "s1" }
        assertEquals(s1.summary, StepState.PASS, s1.state)
        assertTrue((s1.numbers["faults"] ?: 0.0) >= 3.0)
        assertTrue(link.calls.contains("drop"))
        assertFalse(link.running)
    }

    @Test
    fun aSoakCountsABeltStillWindingDownAfterALinkFaultAsThatFaults() = runBlocking {
        // The board ends the lease on the lost link, but the belt still reads moving for a while
        // after the tablet is back: that stop is the fault's, and the soak restarts the belt.
        val link = FakeTortureLink(scope, safetyPausesOnDrop = true, stopsOnDropMs = 400); up(link)
        val r = withTimeout(60_000) { runner(link, pace = pace.copy(soakMsOverride = 5_000, soakFaultEveryMs = 1_000, linkFaultSettleMs = 1_000)).run(Suite.SOAK, 1.5, 45) }
        val s1 = r.steps.single { it.id == "s1" }
        assertEquals("${s1.summary} ${s1.numbers}", StepState.PASS, s1.state)
        assertTrue("the mode flip ran: ${s1.numbers}", (s1.numbers["faults"] ?: 0.0) >= 4.0)
        assertTrue(s1.numbers.toString(), (s1.numbers["restarts_after_link_loss"] ?: 0.0) >= 1.0)
        assertFalse(link.running && link.speedTenths > 0)
    }

    @Test
    fun aWorkoutThatKeepsGoingPastAnIntervalChangePasses() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val r = withTimeout(60_000) { runner(link, only = "b4").run(Suite.BELT, 1.5, 45) }
        val b4 = r.steps.single { it.id == "b4" }
        assertEquals(b4.summary, StepState.PASS, b4.state)
    }

    @Test
    fun aBeltHeldAtZeroAfterAnIntervalChangeFails() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.leaseLostAtBoundaryMs = 300
        val r = withTimeout(60_000) { runner(link, only = "b4").run(Suite.BELT, 1.5, 45) }
        val b4 = r.steps.single { it.id == "b4" }
        assertEquals(StepState.FAIL, b4.state)
        assertTrue(b4.summary, b4.summary.contains("interval change"))
        assertFalse(link.running && link.speedTenths > 0)
        assertEquals("a failure on one link ends the step", 1, link.calls.count { it.startsWith("intervals") })
    }

    @Test
    fun aStopDuringTheUploadKeepsTheProgramFromStarting() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.ownerStopsDuringUpload = true
        val r = withTimeout(60_000) { runner(link, only = "b4").run(Suite.BELT, 1.5, 45) }
        assertTrue(link.calls.contains("load:2"))
        assertFalse(link.calls.any { it.startsWith("intervals") })
        assertEquals(StepState.SKIP, r.steps.single { it.id == "b4" }.state)
    }

    @Test
    fun aSoakFaultThatNeverTakesFailsTheSoak() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.ignoresDrop = true
        val r = withTimeout(60_000) { runner(link, pace = pace.copy(soakMsOverride = 6_000, soakFaultEveryMs = 500, linkFaultSettleMs = 300)).run(Suite.SOAK, 1.5, 45) }
        val s1 = r.steps.single { it.id == "s1" }
        assertEquals(s1.summary, StepState.FAIL, s1.state)
        assertTrue(s1.summary, s1.summary.contains("never took"))
        assertFalse(link.running && link.speedTenths > 0)
    }

    @Test
    fun aProgramStuckInItsFirstIntervalFailsB4() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.stuckInFirstInterval = true
        val r = withTimeout(60_000) { runner(link, only = "b4").run(Suite.BELT, 1.5, 45) }
        val b4 = r.steps.single { it.id == "b4" }
        assertEquals(b4.summary, StepState.FAIL, b4.state)
        assertTrue(b4.summary, b4.summary.contains("second interval"))
    }

    @Test
    fun aSoakStopAfterALinkFaultWithNoLeaseExpiryEndsTheSoak() = runBlocking {
        // e.g. the console stopped it just after a mode change: nothing proves the fault did it.
        val link = FakeTortureLink(scope, stopsBeltOnDrop = false); up(link) // the drop rides through
        link.noExpiryOnFlip = true
        val r = withTimeout(60_000) { runner(link, pace = pace.copy(soakMsOverride = 6_000, soakFaultEveryMs = 1_000, linkFaultSettleMs = 500)).run(Suite.SOAK, 1.5, 45) }
        val s1 = r.steps.single { it.id == "s1" }
        assertEquals(s1.summary, StepState.FAIL, s1.state)
        assertTrue(s1.summary, s1.summary.contains("lease"))
        assertEquals(1, link.calls.count { it.startsWith("start") })
    }

    private suspend fun up(link: FakeTortureLink) = withTimeout(2_000) { while (!link.connected.value) delay(5) }

    @Test
    fun aTreadmillInUseIsLeftAlone() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.running = true; link.speedTenths = 25
        val r = withTimeout(10_000) { runner(link).run(Suite.QUICK, 1.5, 45) }
        assertEquals(Verdict.INCOMPLETE, r.verdict)
        assertTrue(r.steps.all { it.state == StepState.SKIP })
        assertFalse(link.calls.any { it == "stop" || it == "estop" || it.startsWith("start") || it.startsWith("mode") })
        assertTrue(link.running)
    }

    @Test
    fun theSoakNeverRestartsAfterTheOwnerStops() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val r = runner(link, pace = pace.copy(soakMsOverride = 60_000))
        assertTrue(r.start(Suite.SOAK, 1.5, 45))
        withTimeout(5_000) { while (!link.running) delay(5) }
        link.ownerStop()
        withTimeout(15_000) { while (r.state.value.running) delay(10) }
        assertEquals(1, link.calls.count { it.startsWith("start") })
        assertFalse(link.running)
        assertEquals(Verdict.INCOMPLETE, r.state.value.verdict)
    }

    @Test
    fun aSoakStopNoFaultExplainsEndsItWithoutARestart() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val r = runner(link, pace = pace.copy(soakMsOverride = 60_000))
        assertTrue(r.start(Suite.SOAK, 1.5, 45))
        withTimeout(5_000) { while (!link.running) delay(5) }
        link.running = false; link.speedTenths = 0 // e.g. paused from the console
        withTimeout(15_000) { while (r.state.value.running) delay(10) }
        assertEquals(1, link.calls.count { it.startsWith("start") })
        assertEquals(StepState.FAIL, r.state.value.steps.single { it.id == "s1" }.state)
    }

    @Test
    fun aFailedBeltStepKeepsTheLaterOnesFromMovingTheBelt() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val r = withTimeout(30_000) { runner(link, safety = failingBeltSuite()).run(Suite.BELT, 1.5, 45) }
        assertEquals(StepState.FAIL, r.steps.single { it.id == "b1" }.state)
        assertEquals(StepState.SKIP, r.steps.single { it.id == "b2" }.state)
        assertEquals(StepState.SKIP, r.steps.single { it.id == "b3" }.state)
        assertFalse(link.calls.any { it.startsWith("start") })
    }

    @Test
    fun aNewRunWaitsUntilTheCancelledOneHasCleanedUp() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val r = runner(link, pace = pace.copy(soakMsOverride = 60_000))
        assertTrue(r.start(Suite.SOAK, 1.5, 45))
        withTimeout(5_000) { while (!link.running) delay(5) }
        r.cancel()
        assertFalse(r.start(Suite.QUICK))
        withTimeout(15_000) { while (r.isActive()) delay(10) }
        assertFalse(r.state.value.running)
    }

    @Test
    fun aBeltThatWillNotStopFailsTheRun() = runBlocking {
        val link = FakeTortureLink(scope, honorsStop = false); up(link)
        link.ignoresEstop = true
        val r = withTimeout(60_000) { runner(link, pace = pace.copy(soakMsOverride = 300)).run(Suite.SOAK, 1.5, 45) }
        assertEquals(Verdict.FAIL, r.verdict)
    }

    @Test
    fun aRealWorkoutsRecordIsSavedBeforeHistoryIsTurnedOff() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.lastRunPending = true // the owner's finished workout, not yet in history
        val r = withTimeout(30_000) { runner(link).run(Suite.SOAK, 1.5, 45) }
        assertFalse(link.calls.any { it.startsWith("start") })
        assertEquals(Verdict.INCOMPLETE, r.verdict)
        assertFalse(link.runsOutOfHistory)
        assertFalse(link.historyEverSuppressed)
    }

    @Test
    fun aQuickRunNeverTouchesHistory() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        withTimeout(30_000) { runner(link).run(Suite.QUICK, 1.5, 45) }
        assertFalse(link.historyEverSuppressed)
    }

    @Test
    fun aDropThatDoesNotTakeIsAFailureNotAReconnect() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        link.ignoresDrop = true
        val r = withTimeout(30_000) { runner(link).run(Suite.QUICK, 1.5, 45) }
        val q3 = r.steps.single { it.id == "q3" }
        assertEquals(StepState.FAIL, q3.state)
        assertTrue(q3.summary, q3.summary.contains("did not drop"))
    }

    @Test
    fun aSafetyPausedBeltCountsAsStoppedAfterALinkLoss() = runBlocking {
        val link = FakeTortureLink(scope, safetyPausesOnDrop = true); up(link)
        val r = withTimeout(30_000) { runner(link).run(Suite.BELT, 1.5, 45) }
        assertEquals(r.steps.single { it.id == "b2" }.summary, StepState.PASS, r.steps.single { it.id == "b2" }.state)
    }

    @Test
    fun theEndCountIsReadAfterTheLinkComesBack() = runBlocking {
        // The real b4 ends on the bridge and Auto moves back to direct as the run ends: the
        // board's final lease count was read while no link was up, and the report lost it.
        val link = FakeTortureLink(scope).apply { logNeedsLink = true; expiries = 3 }
        val reconnecting = StepDef("x1", "Ends while the link reconnects", needsBelt = false) {
            link.reconnectMs = 9_000L
            link.dropLink()
            StepOutcome(StepState.PASS, "dropped")
        }
        val r = withTimeout(60_000) {
            TortureRunner(
                link = link, belt = BeltGuard(link, lapseMs = 300), modes = ModeRestore(storeOf(link)), safety = null,
                scope = scope, build = "test", writeReport = { "mem" }, stepsFor = { listOf(reconnecting) },
                confirmWaitMs = 500, linkWaitMs = 2_000,
            ).run(Suite.QUICK, 1.5, 45)
        }
        assertEquals(3, r.board.expiriesAtStart)
        assertEquals(3, r.board.expiriesAtEnd)
    }
}
