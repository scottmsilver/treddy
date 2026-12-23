package com.precor.treadmill.ui.util

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/**
 * Trailing debounce: coalesces rapid calls and fires after [delayMs] of quiet.
 *
 * Unlike a naive `job?.cancel(); job = scope.launch { ... }`, an already-executing [action]
 * is NOT cancelled when a newer value arrives while it is talking
 * to the board. Instead, newer values are
 * coalesced while [action] runs and sent after [delayMs] once [action] completes cleanly.
 *
 * Explicit [cancel] (used by Stop/Pause) still clears any pending value and cancels
 * immediately — including an in-flight [action] — so no queued motion command can fire
 * after Stop/Pause.
 */
class TrailingDebounce<T>(
    private val delayMs: Long,
    private val scope: CoroutineScope,
    private val action: suspend (T) -> Unit,
) {
    private val lock = Any()
    private var workerJob: Job? = null
    private var hasPending = false
    private var pendingValue: T? = null
    private var inAction = false
    private var epoch = 0L

    fun invoke(value: T) {
        val jobToCancel: Job?
        val shouldLaunch: Boolean
        val myEpoch: Long
        synchronized(lock) {
            pendingValue = value
            hasPending = true
            if (inAction) {
                // Let the in-flight call finish; the loop below picks up pendingValue immediately.
                jobToCancel = null
                shouldLaunch = false
                myEpoch = epoch
            } else {
                // Still inside delay(delayMs) — restart the trailing timer without touching I/O.
                jobToCancel = workerJob
                myEpoch = ++epoch
                shouldLaunch = true
            }
        }
        jobToCancel?.cancel()
        if (!shouldLaunch) return

        val launched = scope.launch {
            while (true) {
                delay(delayMs)
                val next: T
                synchronized(lock) {
                    if (epoch != myEpoch || !hasPending) {
                        if (epoch == myEpoch) workerJob = null
                        return@launch
                    }
                    @Suppress("UNCHECKED_CAST")
                    next = pendingValue as T
                    hasPending = false
                    pendingValue = null
                    inAction = true
                }
                var threw = true
                try {
                    action(next)
                    threw = false
                } finally {
                    synchronized(lock) {
                        if (epoch == myEpoch) {
                            inAction = false
                            if (threw) {
                                hasPending = false
                                pendingValue = null
                                workerJob = null
                            } else if (!hasPending) {
                                workerJob = null
                            }
                        }
                    }
                }
                val keepLooping = synchronized(lock) { epoch == myEpoch && hasPending }
                if (!keepLooping) break
            }
        }
        synchronized(lock) {
            if (epoch == myEpoch) {
                workerJob = launched
            } else {
                launched.cancel()
            }
        }
    }

    fun cancel() {
        val jobToCancel: Job?
        synchronized(lock) {
            epoch++
            hasPending = false
            pendingValue = null
            inAction = false
            jobToCancel = workerJob
            workerJob = null
        }
        jobToCancel?.cancel()
    }
}

/**
 * Leading-edge guard: fires immediately, then ignores calls while in flight and for [delayMs]
 * after completion. Uses a monotonic clock so wall-clock/NTP jumps cannot unlock early or
 * freeze the guard.
 */
class LeadingGuard(
    private val delayMs: Long,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    private val lock = Any()
    private var blockedUntil = Long.MIN_VALUE
    private var inFlight = false

    suspend fun tryExecuteSuspend(action: suspend () -> Unit): Boolean {
        synchronized(lock) {
            val now = clockMs()
            if (inFlight || now < blockedUntil) return false
            inFlight = true
            blockedUntil = now + delayMs
        }
        try {
            action()
        } finally {
            synchronized(lock) {
                inFlight = false
                val postComplete = clockMs() + delayMs
                if (postComplete > blockedUntil) {
                    blockedUntil = postComplete
                }
            }
        }
        return true
    }
}
