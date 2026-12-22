package com.precor.treadmill.torture

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class BeltGuardTest {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    @After
    fun tearDown() = scope.cancel()

    private suspend fun up(link: FakeTortureLink) = withTimeout(2_000) { while (!link.connected.value) delay(5) }

    private suspend fun refused(guard: BeltGuard, mph: Double = 1.5): String? =
        try { guard.use(mph) { }; null } catch (e: BeltRefused) { e.message }

    @Test
    fun theBeltNeverMovesWithoutTheOwnersTap() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link)
        assertTrue(refused(guard)!!.contains("not confirmed"))
        assertFalse(link.calls.any { it.startsWith("start") })
    }

    @Test
    fun anAdbStartWaitsForTheTapAndGivesUp() = runBlocking {
        val guard = BeltGuard(FakeTortureLink(scope))
        assertFalse(guard.awaitConfirm(100))
        assertFalse(guard.awaitingConfirm.value)
    }

    @Test
    fun refusesWhenTheBeltIsAlreadyMovingOrTooFast() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        assertTrue(refused(guard, 2.1)!!.contains("outside"))
        link.running = true; link.speedTenths = 10
        assertTrue(refused(guard)!!.contains("moving"))
    }

    @Test
    fun stopsAfterTheStepEndsWellOrBadly() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        guard.use(1.5) { link.quickStart(1.5, 5) }
        assertFalse(link.running)
        try {
            guard.use(1.5) { link.quickStart(1.5, 5); error("step blew up") }
            fail()
        } catch (e: IllegalStateException) {
            assertEquals("step blew up", e.message)
        }
        assertFalse(link.running)
        assertEquals(2, link.calls.count { it == "stop" })
    }

    @Test
    fun stopsWhenTheRunIsCancelledMidStep() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        val job = scope.launch { guard.use(1.5) { link.quickStart(1.5, 5); delay(60_000) } }
        withTimeout(2_000) { while (!link.running) delay(5) }
        job.cancelAndJoin()
        assertFalse(link.running)
    }

    @Test
    fun aBoardThatIgnoresStopGetsAnEmergencyStop() = runBlocking {
        val link = FakeTortureLink(scope, honorsStop = false); up(link)
        val guard = BeltGuard(link, escalateMs = 200).also { it.confirmClear() }
        guard.use(1.5) { link.quickStart(1.5, 5) }
        assertTrue(link.calls.contains("estop"))
        assertFalse(link.running)
    }

    @Test
    fun aBeltThatNeverStopsFailsLoudly() = runBlocking {
        val link = FakeTortureLink(scope, honorsStop = false); up(link)
        val guard = BeltGuard(link, escalateMs = 100, confirmMs = 2_500, lapseMs = 300).also { it.confirmClear() }
        try {
            guard.use(1.5) { link.quickStart(1.5, 5); link.connected.value = false } // no more reports
            fail("should not pass")
        } catch (e: BeltNotStopped) {
            assertTrue(link.calls.count { it == "estop" } >= 2) // E-stop, again and again
        }
        // Last resort: stop renewing the board's lease so it stops the belt itself, then resume.
        assertTrue(link.keepAlivesEverHeld)
        assertFalse(link.keepAlivesHeld)
    }

    @Test
    fun aStopDuringThePreCheckKeepsTheBeltStill() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        link.onFrameRead = { link.ownerStop() } // lands while use() waits for a fresh report
        val e = try { guard.use(1.5) { link.quickStart(1.5, 5) }; null } catch (e: BeltInterrupted) { e }
        assertTrue(e!!.ownerStop)
        assertFalse(link.calls.any { it.startsWith("start") })
    }

    @Test
    fun aHairOverTheCapIsEmergencyStopped() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        val e = try {
            withTimeout(5_000) { guard.use(1.5) { link.quickStart(1.5, 5); delay(100); link.speedTenths = 21; delay(10_000) } }
            null
        } catch (e: BeltInterrupted) { e }
        assertFalse(e!!.ownerStop)
        assertTrue(link.calls.contains("estop"))
    }

    @Test
    fun aNonsenseCapFallsBackToTheHardCap() {
        assertEquals(BeltGuard.HARD_CAP_MPH, BeltGuard(FakeTortureLink(scope), capMph = Double.NaN).capMph, 0.0)
        assertEquals(BeltGuard.HARD_CAP_MPH, BeltGuard(FakeTortureLink(scope), capMph = -1.0).capMph, 0.0)
    }

    @Test
    fun reportsThatStopArrivingWhileMovingEndTheTest() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link, staleMs = 500, escalateMs = 100, confirmMs = 300, lapseMs = 100).also { it.confirmClear() }
        val t0 = link.nowMs()
        val e = try {
            withTimeout(8_000) { guard.use(1.5) { link.quickStart(1.5, 5); delay(100); link.reportsStoppedAt = link.nowMs(); delay(20_000) } }
            null
        } catch (e: Exception) { e }
        assertTrue("$e", e is BeltInterrupted || e is BeltNotStopped)
        assertTrue(link.calls.contains("estop"))
        assertTrue(link.nowMs() - t0 < 5_000)
    }

    @Test
    fun theOwnersStopEndsTheStepAndTheBeltStaysStopped() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        val e = try {
            withTimeout(5_000) { guard.use(1.5) { link.quickStart(1.5, 5); delay(100); link.ownerStop(); delay(10_000) } }
            null
        } catch (e: BeltInterrupted) { e }
        assertTrue(e!!.ownerStop)
        assertFalse(link.running)
        assertEquals(1, link.calls.count { it.startsWith("start") })
        val again = try { guard.use(1.5) { link.quickStart(1.5, 5) }; null } catch (e: BeltInterrupted) { e }
        assertTrue(again!!.ownerStop)
        assertEquals(1, link.calls.count { it.startsWith("start") })
    }

    @Test
    fun aSpeedOverTheCapIsEmergencyStopped() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        val e = try {
            withTimeout(5_000) { guard.use(1.5) { link.quickStart(1.5, 5); delay(100); link.speedTenths = 35; delay(10_000) } }
            null
        } catch (e: BeltInterrupted) { e }
        assertFalse(e!!.ownerStop)
        assertTrue(link.calls.contains("estop"))
        assertFalse(link.running)
    }

    @Test
    fun anOldReportDoesNotAuthorizeMotion() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link, freshMs = 300).also { it.confirmClear() }
        link.reportsStoppedAt = link.nowMs()
        assertTrue(refused(guard)!!.contains("report"))
        assertFalse(link.calls.any { it.startsWith("start") })
    }

    @Test
    fun anUnknownBeltSpeedIsNotRest() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link).also { it.confirmClear() }
        link.busSpeedUnknown = true
        assertTrue(refused(guard)!!.contains("moving"))
    }

    @Test
    fun theCapCannotBeRaisedAndNonsenseSpeedsAreRefused() = runBlocking {
        val link = FakeTortureLink(scope); up(link)
        val guard = BeltGuard(link, capMph = 5.0).also { it.confirmClear() }
        assertEquals(BeltGuard.HARD_CAP_MPH, guard.capMph, 0.0)
        assertTrue(refused(guard, 3.0)!!.contains("outside"))
        assertTrue(refused(guard, Double.NaN)!!.contains("outside"))
    }

    @Test
    fun aFailedEmergencyStopIsSentAgain() = runBlocking {
        val link = FakeTortureLink(scope, honorsStop = false); up(link)
        link.failingEstops = 2
        val guard = BeltGuard(link, escalateMs = 200).also { it.confirmClear() }
        guard.use(1.5) { link.quickStart(1.5, 5) }
        assertFalse(link.running)
        assertEquals(3, link.calls.count { it == "estop" })
    }
}
