package com.precor.treadmill.ui.navigation

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class WorkoutAutoNavTrackerTest {

    private fun snap(
        programRunning: Boolean = false,
        programPaused: Boolean = false,
        programName: String? = null,
        programDuration: Double = 0.0,
        programElapsed: Double = 0.0,
        sessionActive: Boolean = false,
        programCompleted: Boolean = false,
    ) = WorkoutAutoNavSnapshot(
        programRunning = programRunning,
        programPaused = programPaused,
        programName = programName,
        programDuration = programDuration,
        programElapsed = programElapsed,
        sessionActive = sessionActive,
        programCompleted = programCompleted,
    )

    @Test
    fun idleToProgramStartOrManualBeltStartFromLobbyNavigatesToRunning() {
        // Case 1: Idle -> structured program starts from Lobby
        val progTracker = WorkoutAutoNavTracker()
        assertFalse(progTracker.onSnapshot(snap(), Routes.LOBBY))
        assertTrue(
            "Starting a program from Lobby must flip to Running",
            progTracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Run", programDuration = 1200.0),
                Routes.LOBBY,
            ),
        )

        // Case 2: Idle -> manual belt start / set_speed(>0) where session.active flips true while program.running stays false
        val beltTracker = WorkoutAutoNavTracker()
        assertFalse(beltTracker.onSnapshot(snap(), Routes.LOBBY))
        assertTrue(
            "Starting manual belt (session.active=true, program.running=false) from Lobby must flip to Running",
            beltTracker.onSnapshot(snap(sessionActive = true), Routes.LOBBY),
        )
    }

    @Test
    fun doesNotFightUserWhoIntentionallyTapsHomeWhileWorkoutIsAlreadyRunning() {
        val tracker = WorkoutAutoNavTracker()
        assertFalse(tracker.onSnapshot(snap(), Routes.LOBBY))
        // Workout starts while on Running (user tapped Manual)
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Tempo", programDuration = 900.0, sessionActive = true),
                Routes.RUNNING,
            ),
        )
        // User intentionally taps Home -> arrives on Lobby while same workout is still ticking
        assertFalse(
            "Tapping Home during an already-running workout must NOT yank back to Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Tempo", programDuration = 900.0, programElapsed = 12.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Tempo", programDuration = 900.0, programElapsed = 13.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
    }

    @Test
    fun startingNewProgramRestartingSameProgramOrResumingPausedProgramFromLobbyNavigatesToRunning() {
        val tracker = WorkoutAutoNavTracker()
        assertFalse(tracker.onSnapshot(snap(), Routes.LOBBY))

        // Workout A running on Running screen, then user returns to Lobby
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Easy Walk", programDuration = 600.0, programElapsed = 30.0, sessionActive = true),
                Routes.RUNNING,
            ),
        )
        // Program A paused while user is on Lobby -> should not navigate on pause
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programPaused = true, programName = "Easy Walk", programDuration = 600.0, programElapsed = 30.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        // User resumes via voice from Lobby -> paused true->false flips to Running!
        assertTrue(
            "Resuming a paused program from Lobby must flip to Running",
            tracker.onSnapshot(
                snap(programRunning = true, programPaused = false, programName = "Easy Walk", programDuration = 600.0, programElapsed = 31.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )

        // User starts a DIFFERENT program while previous program was already running -> flips to Running!
        assertTrue(
            "Starting a new program while another was running must flip to Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Intervals", programDuration = 1200.0, programElapsed = 0.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )

        // Advance elapsed to 45s on Lobby, then restart the SAME program (elapsed resets to 0s) -> flips to Running!
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Intervals", programDuration = 1200.0, programElapsed = 45.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        assertTrue(
            "Restarting the same program from Lobby (elapsed reset) must flip to Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Intervals", programDuration = 1200.0, programElapsed = 0.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
    }

    @Test
    fun skipExtendAndPrevDoNotBounceUserBrowsingLobbyBackToRunning() {
        val tracker = WorkoutAutoNavTracker()
        assertFalse(tracker.onSnapshot(snap(), Routes.RUNNING))
        // Workout already running on Running screen, then user intentionally taps Home to browse Lobby
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Climb", programDuration = 1200.0, programElapsed = 299.0, sessionActive = true),
                Routes.RUNNING,
            ),
        )
        assertFalse(
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Climb", programDuration = 1200.0, programElapsed = 300.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        // extend_interval increases totalDuration while user browses Lobby -> must NOT bounce
        assertFalse(
            "extend_interval duration change must not bounce Lobby -> Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Climb", programDuration = 1260.0, programElapsed = 301.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        // skip_interval shrinks totalDuration -> must NOT bounce
        assertFalse(
            "skip_interval duration change must not bounce Lobby -> Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Climb", programDuration = 1140.0, programElapsed = 302.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        // prev_interval jumps elapsed backward to previous interval (302 -> 180) -> must NOT bounce
        assertFalse(
            "prev_interval elapsed rewind must not bounce Lobby -> Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Climb", programDuration = 1140.0, programElapsed = 180.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
        // P1 #7: prev_interval rewinding from interval 1 back to interval 0 (elapsed=0.0) must NOT bounce!
        assertFalse(
            tracker.onSnapshot(
                WorkoutAutoNavSnapshot(true, false, "Hill Climb", 1140.0, 185.0, true, currentInterval = 1),
                Routes.LOBBY,
            ),
        )
        assertFalse(
            "prev_interval rewind from interval 1 -> 0 (elapsed=0.0) must not bounce Lobby -> Running",
            tracker.onSnapshot(
                WorkoutAutoNavSnapshot(true, false, "Hill Climb", 1140.0, 0.0, true, currentInterval = 0),
                Routes.LOBBY,
            ),
        )
    }

    @Test
    fun startingProgramWhileManualBeltWasAlreadyMovingFromLobbyNavigatesToRunning() {
        val tracker = WorkoutAutoNavTracker()
        assertFalse(tracker.onSnapshot(snap(), Routes.LOBBY))
        // Belt started manually while user was on Running
        assertFalse(tracker.onSnapshot(snap(sessionActive = true), Routes.RUNNING))
        // User goes to Lobby and starts a structured program via voice -> programRunning false->true flips to Running!
        assertTrue(
            "Starting a program from Lobby while manual belt was already active must flip to Running",
            tracker.onSnapshot(
                snap(programRunning = true, programName = "5K Prep", programDuration = 1800.0, sessionActive = true),
                Routes.LOBBY,
            ),
        )
    }

    @Test
    fun neverNavigatesFromSetupProfilesDebugOrAlreadyRunningRoutes() {
        for (route in listOf(Routes.SETUP, Routes.PROFILES, Routes.DEBUG, Routes.RUNNING)) {
            val tracker = WorkoutAutoNavTracker()
            assertFalse(tracker.onSnapshot(snap(), route))
            assertFalse(
                "Must not auto-navigate from $route",
                tracker.onSnapshot(snap(programRunning = true, sessionActive = true), route),
            )
        }
    }

    @Test
    fun appNavigationWiresEdgeTriggeredTrackerSessionStateLaunchSingleTopAndDismissesSheets() {
        val navSource = File(
            "src/main/java/com/precor/treadmill/ui/navigation/AppNavigation.kt",
        ).readText()
        assertTrue(
            "AppNavigation must collect viewModel.session for belt-start auto-navigation",
            navSource.contains("viewModel.session.collectAsState()"),
        )
        assertTrue(
            "AppNavigation must use WorkoutAutoNavTracker",
            navSource.contains("WorkoutAutoNavTracker()"),
        )
        assertTrue(
            "AppNavigation must collect explicit workoutStarted signals from voiceViewModel and viewModel",
            navSource.contains("voiceViewModel.workoutStarted.collect") &&
                navSource.contains("viewModel.workoutStarted.collect"),
        )
        val autoNavBlock = navSource
            .substringAfter("val navigateToRunningIfInLobby")
            .substringBefore("// Orientation detection")
        assertTrue(
            "Auto-navigation to Running must dismiss open chat/settings sheets and use launchSingleTop = true",
            autoNavBlock.contains("showChat = false") &&
                autoNavBlock.contains("showSettings = false") &&
                autoNavBlock.contains("launchSingleTop = true"),
        )
        assertTrue(
            "AppNavigation must handle TO_LOBBY auto-navigation with popUpTo(Routes.LOBBY)",
            autoNavBlock.contains("WorkoutAutoNavAction.TO_LOBBY") &&
                autoNavBlock.contains("popUpTo(Routes.LOBBY)") &&
                autoNavBlock.contains("programCompleted = programState.completed"),
        )
    }

    @Test
    fun stoppingRunningProgramOrManualBeltOnRunningRouteReturnsToLobby() {
        // Case 1: Active structured program stopped (even if sessionActive clears one frame later)
        val progTracker = WorkoutAutoNavTracker()
        assertEquals(
            WorkoutAutoNavAction.NONE,
            progTracker.onSnapshotAction(
                snap(programRunning = true, programName = "Hill Run", programDuration = 1200.0, sessionActive = true),
                Routes.RUNNING,
            ),
        )
        assertEquals(
            "Stopping a running program on Running route must return to Lobby",
            WorkoutAutoNavAction.TO_LOBBY,
            progTracker.onSnapshotAction(
                snap(programRunning = false, programPaused = false, programName = "Hill Run", programDuration = 1200.0, sessionActive = true),
                Routes.RUNNING,
            ),
        )
        // Follow-up frame on Lobby clearing sessionActive must stay on Lobby (never bounce back)
        assertEquals(
            WorkoutAutoNavAction.NONE,
            progTracker.onSnapshotAction(
                snap(programRunning = false, programPaused = false, programName = "Hill Run", programDuration = 1200.0, sessionActive = false),
                Routes.LOBBY,
            ),
        )

        // Case 1b: Reopening Running before delayed sessionActive=false arrives must NOT double-eject!
        val reopenTracker = WorkoutAutoNavTracker()
        reopenTracker.onSnapshotAction(
            snap(programRunning = true, programName = "Hill Run", sessionActive = true),
            Routes.RUNNING,
        )
        assertEquals(
            WorkoutAutoNavAction.TO_LOBBY,
            reopenTracker.onSnapshotAction(
                snap(programRunning = false, programPaused = false, programName = "Hill Run", sessionActive = true),
                Routes.RUNNING,
            ),
        )
        // User immediately reopens Running before trailing session.active: true->false frame arrives
        assertEquals(
            "Delayed session.active=false after structured program stop must NOT double-eject Running",
            WorkoutAutoNavAction.NONE,
            reopenTracker.onSnapshotAction(
                snap(programRunning = false, programPaused = false, programName = "Hill Run", sessionActive = false),
                Routes.RUNNING,
            ),
        )

        // Case 2: Paused program reset/stopped on Running route -> returns to Lobby
        val resetTracker = WorkoutAutoNavTracker()
        assertEquals(
            WorkoutAutoNavAction.NONE,
            resetTracker.onSnapshotAction(
                snap(programRunning = true, programPaused = true, programName = "Tempo", sessionActive = true),
                Routes.RUNNING,
            ),
        )
        assertEquals(
            "Resetting/stopping a paused program on Running route must return to Lobby",
            WorkoutAutoNavAction.TO_LOBBY,
            resetTracker.onSnapshotAction(
                snap(programRunning = false, programPaused = false, programName = "Tempo", sessionActive = false),
                Routes.RUNNING,
            ),
        )

        // Case 3: Manual belt run (sessionActive only) stopped on Running route -> returns to Lobby
        val manualTracker = WorkoutAutoNavTracker()
        assertEquals(
            WorkoutAutoNavAction.NONE,
            manualTracker.onSnapshotAction(snap(sessionActive = true), Routes.RUNNING),
        )
        assertEquals(
            "Stopping a manual belt session on Running route must return to Lobby",
            WorkoutAutoNavAction.TO_LOBBY,
            manualTracker.onSnapshotAction(snap(sessionActive = false), Routes.RUNNING),
        )
    }

    @Test
    fun pausingCompletingOrVisitingRunningWhileIdleNeverEjectsToLobby() {
        // Pausing stays on Running
        val pauseTracker = WorkoutAutoNavTracker()
        pauseTracker.onSnapshotAction(
            snap(programRunning = true, programPaused = false, programName = "Intervals", sessionActive = true),
            Routes.RUNNING,
        )
        assertEquals(
            "Pausing a workout must keep user on Running",
            WorkoutAutoNavAction.NONE,
            pauseTracker.onSnapshotAction(
                snap(programRunning = true, programPaused = true, programName = "Intervals", sessionActive = false),
                Routes.RUNNING,
            ),
        )

        // Normal program completion stays on Running so user sees summary
        val completeTracker = WorkoutAutoNavTracker()
        completeTracker.onSnapshotAction(
            snap(programRunning = true, programName = "5K", programDuration = 1500.0, programElapsed = 1499.0, sessionActive = true),
            Routes.RUNNING,
        )
        assertEquals(
            "Completing a program must keep user on Running for completion summary",
            WorkoutAutoNavAction.NONE,
            completeTracker.onSnapshotAction(
                snap(programRunning = false, programCompleted = true, programName = "5K", programDuration = 1500.0, programElapsed = 1500.0, sessionActive = false),
                Routes.RUNNING,
            ),
        )

        // Explicitly opening Running while already idle stays on Running
        val idleVisitTracker = WorkoutAutoNavTracker()
        idleVisitTracker.onSnapshotAction(snap(), Routes.LOBBY)
        assertEquals(
            "User explicitly opening Running while idle must NOT be ejected back to Lobby",
            WorkoutAutoNavAction.NONE,
            idleVisitTracker.onSnapshotAction(snap(), Routes.RUNNING),
        )
    }

    @Test
    fun bottomBarShowsLiveStartOrQuickStartWhenStoppedInsteadOfDisabledStop() {
        val bottomBarSource = File(
            "src/main/java/com/precor/treadmill/ui/screens/running/BottomBar.kt",
        ).readText()
        assertTrue(
            "BottomBar must render Start / Quick Start when neither paused nor running and guard against moving physical console",
            bottomBarSource.contains("else if (isRunning)") &&
                bottomBarSource.contains("""if (hasLoadedProgram) "Start" else "Quick Start"""") &&
                bottomBarSource.contains("val physicalBeltMoving = !status.emulate && (status.speed ?: 0.0) > 0.0") &&
                bottomBarSource.contains("enabled = canStart"),
        )
        assertFalse(
            "BottomBar must not leave a disabled Stop button when stopped",
            bottomBarSource.contains("enabled = isRunning"),
        )
    }
}
