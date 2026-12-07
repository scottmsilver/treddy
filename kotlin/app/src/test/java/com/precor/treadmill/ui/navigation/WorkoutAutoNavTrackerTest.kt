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
    ) = WorkoutAutoNavSnapshot(
        programRunning = programRunning,
        programPaused = programPaused,
        programName = programName,
        programDuration = programDuration,
        programElapsed = programElapsed,
        sessionActive = sessionActive,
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
        assertFalse(
            "AppNavigation must stay on Running when stopped (no TO_LOBBY auto-ejection)",
            autoNavBlock.contains("TO_LOBBY") || autoNavBlock.contains("navigateToLobbyIfRunning"),
        )
    }

    @Test
    fun stoppingOrPausingWorkoutOnRunningRouteStaysOnRunningWithoutEjectingToLobby() {
        // Active structured program stopped (e.g. voice stop or loadProgram before start) stays on Running
        val progTracker = WorkoutAutoNavTracker()
        assertFalse(
            progTracker.onSnapshot(
                snap(programRunning = true, programName = "Hill Run", programDuration = 1200.0, sessionActive = true),
                Routes.RUNNING,
            ),
        )
        assertFalse(
            "Stopping a running program on Running route must stay on Running",
            progTracker.onSnapshot(
                snap(programRunning = false, programPaused = false, programName = "Hill Run", programDuration = 1200.0, sessionActive = false),
                Routes.RUNNING,
            ),
        )

        // Paused program reset/stopped on Running stays on Running
        val resetTracker = WorkoutAutoNavTracker()
        assertFalse(
            resetTracker.onSnapshot(
                snap(programRunning = true, programPaused = true, programName = "Tempo", sessionActive = true),
                Routes.RUNNING,
            ),
        )
        assertFalse(
            resetTracker.onSnapshot(
                snap(programRunning = false, programPaused = false, programName = "Tempo", sessionActive = false),
                Routes.RUNNING,
            ),
        )

        // Manual belt run stopped on Running stays on Running
        val manualTracker = WorkoutAutoNavTracker()
        assertFalse(manualTracker.onSnapshot(snap(sessionActive = true), Routes.RUNNING))
        assertFalse(manualTracker.onSnapshot(snap(sessionActive = false), Routes.RUNNING))

        // Explicitly opening Running while already idle stays on Running
        val idleVisitTracker = WorkoutAutoNavTracker()
        assertFalse(idleVisitTracker.onSnapshot(snap(), Routes.LOBBY))
        assertFalse(idleVisitTracker.onSnapshot(snap(), Routes.RUNNING))
    }

    @Test
    fun bottomBarShowsResumeWhenPausedAndStartOverOrStartWhenStoppedInsteadOfDisabledStop() {
        val bottomBarSource = File(
            "src/main/java/com/precor/treadmill/ui/screens/running/BottomBar.kt",
        ).readText()
        assertTrue(
            "BottomBar must render Resume/Reset when paused and Start Over / Start / Quick Start when stopped (guarded on !physicalBeltMoving)",
            bottomBarSource.contains("""text = "Resume"""") &&
                bottomBarSource.contains("else if (isRunning)") &&
                bottomBarSource.contains("""hasLoadedProgram && pgm.totalElapsed > 0.0 -> "Start Over"""") &&
                bottomBarSource.contains("""hasLoadedProgram -> "Start"""") &&
                bottomBarSource.contains("""else -> "Quick Start"""") &&
                bottomBarSource.contains("val physicalBeltMoving = !status.emulate && (status.speed ?: 0.0) > 0.0") &&
                bottomBarSource.contains("enabled = canStart"),
        )
        assertFalse(
            "BottomBar must not leave a disabled Stop button when stopped",
            bottomBarSource.contains("enabled = isRunning"),
        )
    }

    @Test
    fun exitHomeChipVisibilityAndRunningLobbyMiniPlayerWiring() {
        // 1. Pure isExitHomeVisible(...) truth table
        assertTrue(
            "Stopped workout must always show Home chip",
            com.precor.treadmill.ui.screens.running.isExitHomeVisible(
                programRunning = false,
                programPaused = false,
                overlayVisible = false,
                exitRevealed = false,
            ),
        )
        assertTrue(
            "Paused workout must persistently show Home chip",
            com.precor.treadmill.ui.screens.running.isExitHomeVisible(
                programRunning = true,
                programPaused = true,
                overlayVisible = false,
                exitRevealed = false,
            ),
        )
        assertTrue(
            "Running workout with tap-anywhere overlay visible must show Home chip",
            com.precor.treadmill.ui.screens.running.isExitHomeVisible(
                programRunning = true,
                programPaused = false,
                overlayVisible = true,
                exitRevealed = false,
            ),
        )
        assertTrue(
            "Running workout with top-strip exitRevealed must show Home chip",
            com.precor.treadmill.ui.screens.running.isExitHomeVisible(
                programRunning = true,
                programPaused = false,
                overlayVisible = false,
                exitRevealed = true,
            ),
        )
        assertFalse(
            "Running unpaused workout with neither overlay nor exitRevealed stays clean",
            com.precor.treadmill.ui.screens.running.isExitHomeVisible(
                programRunning = true,
                programPaused = false,
                overlayVisible = false,
                exitRevealed = false,
            ),
        )

        // 2. WorkoutAutoNavTracker stays on LOBBY while ticking, then resumes cleanly back to RUNNING
        val tracker = WorkoutAutoNavTracker()
        assertFalse(tracker.onSnapshot(snap(programRunning = true, programName = "Ridge Climb", programDuration = 1200.0, programElapsed = 60.0, sessionActive = true), Routes.RUNNING))
        // Tapped Home -> stays on LOBBY while ticking across multiple seconds & pausing
        assertFalse(tracker.onSnapshot(snap(programRunning = true, programName = "Ridge Climb", programDuration = 1200.0, programElapsed = 61.0, sessionActive = true), Routes.LOBBY))
        assertFalse(tracker.onSnapshot(snap(programRunning = true, programName = "Ridge Climb", programDuration = 1200.0, programElapsed = 62.0, sessionActive = true), Routes.LOBBY))
        assertFalse(tracker.onSnapshot(snap(programRunning = true, programPaused = true, programName = "Ridge Climb", programDuration = 1200.0, programElapsed = 62.0, sessionActive = true), Routes.LOBBY))
        // Resuming from LOBBY navigates cleanly back to RUNNING
        assertTrue(tracker.onSnapshot(snap(programRunning = true, programPaused = false, programName = "Ridge Climb", programDuration = 1200.0, programElapsed = 63.0, sessionActive = true), Routes.LOBBY))

        // 3. AppNavigation, NavRail, LobbyScreen, and MiniStatusCard wiring & 0.00 fps idle guards
        val navSource = File("src/main/java/com/precor/treadmill/ui/navigation/AppNavigation.kt").readText()
        assertTrue(
            "AppNavigation must route LobbyScreen -> Running via launchSingleTop navigateTo(Routes.RUNNING)",
            navSource.contains("onNavigateToRun = {\n                        navigateTo(Routes.RUNNING)"),
        )
        assertTrue(
            "AppNavigation must pass workoutActive to NavRail",
            navSource.contains("workoutActive = sessionState.active || programState.running"),
        )
        val miniCardSource = File("src/main/java/com/precor/treadmill/ui/components/MiniStatusCard.kt").readText()
        assertTrue(
            "MiniStatusCard must cache Canvas Path objects via remember { Path() }",
            miniCardSource.contains("remember { Path() }"),
        )
        assertFalse(
            "MiniStatusCard must never use infinite animations (preserve 0.00 fps idle)",
            miniCardSource.contains("rememberInfiniteTransition"),
        )
        val lobbySource = File("src/main/java/com/precor/treadmill/ui/screens/lobby/LobbyScreen.kt").readText()
        assertFalse(
            "LobbyScreen must replace duplicate Return to Workout button with MiniStatusCard",
            lobbySource.contains("Return to Workout"),
        )
        assertTrue(
            "LobbyScreen must apply widthIn(max = ...) BEFORE fillMaxWidth() so tablet cap takes effect",
            lobbySource.contains(".widthIn(max = if (tablet) 760.dp else Dp.Unspecified)\n                    .fillMaxWidth()"),
        )
        assertTrue(
            "MiniStatusCard must guard Resume against physicalBeltMoving",
            miniCardSource.contains("val physicalBeltMoving = !status.emulate && (status.speed ?: 0.0) > 0.0") &&
                miniCardSource.contains("val canResume = isPaused && !physicalBeltMoving"),
        )
        val navRailSource = File("src/main/java/com/precor/treadmill/ui/components/NavRail.kt").readText()
        assertTrue(
            "NavRail must announce active workout badge for TalkBack accessibility",
            navRailSource.contains("if (showBadge) \"\$label, workout active\" else label"),
        )

        // 4. formatMiniPlayerSubtitle must never crash on '%' characters in AI/custom interval names
        assertEquals(
            "8% Hill Push \u00B7 5.5 mph \u00B7 8.0% incline",
            com.precor.treadmill.ui.components.formatMiniPlayerSubtitle("8% Hill Push", 5.5, 8.0),
        )
        assertEquals(
            "Climb 5% (%s) \u00B7 4.0 mph \u00B7 5.0% incline",
            com.precor.treadmill.ui.components.formatMiniPlayerSubtitle("Climb 5% (%s)", 4.0, 5.0),
        )
        assertEquals(
            "6.2 mph \u00B7 1.5% incline \u00B7 1.25 mi",
            com.precor.treadmill.ui.components.formatMiniPlayerSubtitle(null, 6.2, 1.5, distDisplay = "1.25"),
        )
        assertEquals(
            "NaN Safe \u00B7 0.0 mph \u00B7 0.0% incline",
            com.precor.treadmill.ui.components.formatMiniPlayerSubtitle("NaN Safe", Double.NaN, Double.POSITIVE_INFINITY),
        )
    }
}
