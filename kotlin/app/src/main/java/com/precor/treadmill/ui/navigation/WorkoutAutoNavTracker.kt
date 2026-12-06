package com.precor.treadmill.ui.navigation

internal data class WorkoutAutoNavSnapshot(
    val programRunning: Boolean,
    val programPaused: Boolean,
    val programName: String?,
    val programDuration: Double,
    val programElapsed: Double,
    val sessionActive: Boolean,
    val currentInterval: Int = 0,
)

/**
 * Edge-triggered tracker that decides when the app should auto-navigate from
 * [Routes.LOBBY] to [Routes.RUNNING] without fighting a user who intentionally
 * tapped Home while a workout was already in progress.
 *
 * Stopping a workout keeps the user cleanly on [Routes.RUNNING] (which presents
 * a live Start / Quick Start CTA at 0.00 fps idle) rather than ejecting to Lobby.
 */
internal class WorkoutAutoNavTracker {
    private var previous: WorkoutAutoNavSnapshot? = null

    fun onSnapshot(snapshot: WorkoutAutoNavSnapshot, currentRoute: String): Boolean {
        val prev = previous
        previous = snapshot
        if (prev == null) return false

        val wasActive = prev.programRunning || prev.sessionActive
        val isActive = snapshot.programRunning || snapshot.sessionActive

        val becameActive = !wasActive && isActive
        val programStarted = !prev.programRunning && snapshot.programRunning
        val programResumed = prev.programRunning && prev.programPaused &&
            snapshot.programRunning && !snapshot.programPaused
        val newOrRestartedProgram = snapshot.programRunning && prev.programRunning && (
            snapshot.programName != prev.programName ||
                (snapshot.programElapsed <= 2.0 && prev.programElapsed > 5.0 && snapshot.currentInterval >= prev.currentInterval)
            )

        return currentRoute == Routes.LOBBY &&
            (becameActive || programStarted || programResumed || newOrRestartedProgram)
    }

    fun reset() {
        previous = null
    }
}
