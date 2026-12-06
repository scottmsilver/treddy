package com.precor.treadmill.ui.navigation

internal data class WorkoutAutoNavSnapshot(
    val programRunning: Boolean,
    val programPaused: Boolean,
    val programName: String?,
    val programDuration: Double,
    val programElapsed: Double,
    val sessionActive: Boolean,
    val currentInterval: Int = 0,
    val programCompleted: Boolean = false,
)

internal enum class WorkoutAutoNavAction {
    NONE,
    TO_RUNNING,
    TO_LOBBY,
}

/**
 * Edge-triggered tracker that decides when the app should auto-navigate between
 * [Routes.LOBBY] and [Routes.RUNNING]:
 * - [Routes.LOBBY] -> [Routes.RUNNING] when a workout/belt starts, resumes, or restarts,
 *   without fighting a user who intentionally tapped Home while a workout was already active.
 * - [Routes.RUNNING] -> [Routes.LOBBY] when an active workout/belt is stopped (not paused,
 *   not completed), preventing a frozen post-stop "fugue state" without ejecting a user who
 *   explicitly opened Running while already idle.
 */
internal class WorkoutAutoNavTracker {
    private var previous: WorkoutAutoNavSnapshot? = null
    private var suppressedSessionEndAfterProgramStop: Boolean = false

    fun onSnapshotAction(snapshot: WorkoutAutoNavSnapshot, currentRoute: String): WorkoutAutoNavAction {
        val prev = previous
        previous = snapshot
        if (prev == null) return WorkoutAutoNavAction.NONE

        if (snapshot.programRunning || (!prev.sessionActive && snapshot.sessionActive)) {
            suppressedSessionEndAfterProgramStop = false
        }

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

        if (currentRoute == Routes.LOBBY &&
            (becameActive || programStarted || programResumed || newOrRestartedProgram)
        ) {
            return WorkoutAutoNavAction.TO_RUNNING
        }

        val programStopped = prev.programRunning && !snapshot.programRunning &&
            !snapshot.programPaused && !snapshot.programCompleted
        if (programStopped) {
            // If session.active is still true on this frame, suppress the trailing
            // session.active: true->false edge so reopening Running in between cannot
            // cause a second TO_LOBBY ejection.
            if (snapshot.sessionActive) {
                suppressedSessionEndAfterProgramStop = true
            }
            if (currentRoute == Routes.RUNNING) {
                return WorkoutAutoNavAction.TO_LOBBY
            }
        }

        val manualSessionStopped = prev.sessionActive && !snapshot.sessionActive &&
            !snapshot.programRunning && !snapshot.programPaused && !snapshot.programCompleted
        if (manualSessionStopped) {
            val suppressed = suppressedSessionEndAfterProgramStop
            suppressedSessionEndAfterProgramStop = false
            if (!suppressed && currentRoute == Routes.RUNNING) {
                return WorkoutAutoNavAction.TO_LOBBY
            }
        } else if (!snapshot.sessionActive) {
            suppressedSessionEndAfterProgramStop = false
        }

        return WorkoutAutoNavAction.NONE
    }

    fun onSnapshot(snapshot: WorkoutAutoNavSnapshot, currentRoute: String): Boolean =
        onSnapshotAction(snapshot, currentRoute) == WorkoutAutoNavAction.TO_RUNNING

    fun reset() {
        previous = null
        suppressedSessionEndAfterProgramStop = false
    }
}
