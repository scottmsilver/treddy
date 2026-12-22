package com.precor.treadmill.ui.navigation

import android.os.SystemClock
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import kotlinx.coroutines.delay

/** How long Home or a paused or finished run sits untouched before the app returns to the profile picker. */
const val IDLE_RETURN_MS = 5 * 60_000L

/**
 * Whether the idle clock should run: on Home or the run screen, with the belt stopped, and no
 * workout or a paused or finished one. Never while a program is running, the belt is moving (by
 * app or console), or someone is talking to the coach or has a sheet open.
 */
internal fun idleReturnEligible(
    route: String,
    beltMoving: Boolean,
    programRunning: Boolean,
    programPaused: Boolean,
    voiceActive: Boolean,
    sheetOpen: Boolean,
): Boolean =
    (route == Routes.LOBBY || route == Routes.RUNNING) &&
        !beltMoving &&
        !voiceActive &&
        !sheetOpen &&
        (programPaused || !programRunning)

/** Milliseconds left before the idle return fires, given the last touch. Never negative. */
internal fun idleRemainingMs(nowMs: Long, lastActivityMs: Long, limitMs: Long = IDLE_RETURN_MS): Long =
    (limitMs - (nowMs - lastActivityMs)).coerceAtLeast(0L)

/**
 * The time of the last touch anywhere in the app. A plain field, not Compose state, so a stream
 * of pointer events never recomposes anything.
 */
class ActivityClock {
    @Volatile var lastActivityMs: Long = SystemClock.uptimeMillis()
        private set

    fun touch() {
        lastActivityMs = SystemClock.uptimeMillis()
    }
}

/** Marks [clock] on every pointer event that reaches this subtree, without consuming any. */
fun Modifier.recordActivity(clock: ActivityClock): Modifier = pointerInput(clock) {
    awaitPointerEventScope {
        while (true) {
            awaitPointerEvent(PointerEventPass.Initial)
            clock.touch()
        }
    }
}

/**
 * Calls [onIdle] once [IDLE_RETURN_MS] has passed with no touch while [eligible]. The clock
 * restarts each time the screen becomes eligible, so the five minutes count from the pause or
 * finish, not from the last tap during the walk.
 */
@Composable
fun IdleReturnEffect(eligible: Boolean, clock: ActivityClock, onIdle: () -> Unit) {
    val latestOnIdle by rememberUpdatedState(onIdle)
    LaunchedEffect(eligible, clock) {
        if (!eligible) return@LaunchedEffect
        clock.touch()
        while (true) {
            val remaining = idleRemainingMs(SystemClock.uptimeMillis(), clock.lastActivityMs)
            if (remaining == 0L) {
                latestOnIdle()
                return@LaunchedEffect
            }
            delay(remaining)
        }
    }
}

@Composable
fun rememberActivityClock(): ActivityClock = remember { ActivityClock() }

/**
 * Where the app opens: setup with no server, otherwise "Who's walking?". The server always
 * remembers the last profile, so skipping the picker on that meant nobody else was ever asked,
 * and the lobby's auto-jump to Run fired on the first state the app received.
 */
internal fun startDestinationFor(serverUrl: String): String =
    if (serverUrl.isBlank()) Routes.SETUP else Routes.PROFILES

/** "Hey Treddy" listens only after a profile is picked: Home and Run, not the picker or setup. */
internal fun wakeWordAllowedOn(route: String?): Boolean =
    route == Routes.LOBBY || route == Routes.RUNNING
