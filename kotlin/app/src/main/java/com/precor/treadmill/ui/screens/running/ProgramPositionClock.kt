package com.precor.treadmill.ui.screens.running

import kotlin.math.abs
import kotlin.math.exp
import kotlin.math.max

/**
 * Pure monotonic clock for the Ridgeline HUD marker and `COUNT_DOWN` timer.
 *
 * Instead of springing `animatedMd` toward a static `serverMd` between `/ws`
 * frames (which cancelled `+1.0 * dt` at `serverMd + 1.11s` and snapped
 * backward at `3.0s`), this anchors `expectedPosition` to the arrival timestamp
 * of each server update and extrapolates forward at `1.0 s/s` while advancing.
 * Small clock drift blends smoothly into the moving anchor without pulling
 * backward across integer seconds; genuine seeks (skip / prev / extend / reset)
 * and pause / stop / complete transitions snap immediately.
 */
internal class ProgramPositionClock(
    totalDuration: Double,
    initialPosition: Double,
    initialInterval: Int,
    initialAdvancing: Boolean,
    initialCompleted: Boolean,
    initialTimeNs: Long,
) {
    companion object {
        private const val SNAP_THRESHOLD_SEC = 3.0
        private const val DRIFT_BLEND = 0.2
        private const val EASE_RATE = 1.5
        private const val MAX_NEGATIVE_CORRECTION_RATE = 0.75
        private const val BACKWARD_SEEK_EPSILON = 0.05
    }

    private val maxPosition: Double = totalDuration.coerceAtLeast(0.0)
    var position: Double = initialPosition.coerceIn(0.0, maxPosition)
        private set

    private var anchorPosition: Double = position
    private var anchorTimeNs: Long = initialTimeNs
    private var lastTickNs: Long = initialTimeNs
    private var lastServerPosition: Double = position
    private var lastServerInterval: Int = initialInterval
    private var advancing: Boolean = initialAdvancing && !initialCompleted
    private var completed: Boolean = initialCompleted

    private fun expectedPosition(nowNanos: Long): Double {
        if (!advancing || completed) return anchorPosition
        val elapsedSec = ((nowNanos - anchorTimeNs).coerceAtLeast(0L)) / 1e9
        return (anchorPosition + elapsedSec).coerceIn(0.0, maxPosition)
    }

    fun onServerUpdate(
        serverPosition: Double,
        currentInterval: Int,
        advancing: Boolean,
        completed: Boolean,
        nowNanos: Long,
    ) {
        val clampedServer = serverPosition.coerceIn(0.0, maxPosition)
        val effectiveAdvancing = advancing && !completed

        // Ignore duplicate live snapshots carrying the exact same server tick so
        // repeated integer-second pushes never pull the moving anchor backward.
        if (
            this.advancing && effectiveAdvancing &&
            !this.completed && !completed &&
            currentInterval == lastServerInterval &&
            clampedServer == lastServerPosition
        ) {
            return
        }

        // Freeze immediately on pause, stop, or completion.
        if (!effectiveAdvancing || completed) {
            this.advancing = false
            this.completed = completed
            this.lastServerInterval = currentInterval
            this.lastServerPosition = clampedServer
            this.anchorPosition = clampedServer
            this.anchorTimeNs = nowNanos
            this.lastTickNs = nowNanos
            this.position = clampedServer
            return
        }

        // Start or resume: anchor cleanly at the authoritative server position.
        if (!this.advancing) {
            this.advancing = true
            this.completed = false
            this.lastServerInterval = currentInterval
            this.lastServerPosition = clampedServer
            this.anchorPosition = clampedServer
            this.anchorTimeNs = nowNanos
            this.lastTickNs = nowNanos
            this.position = clampedServer
            return
        }

        val expected = expectedPosition(nowNanos)
        val delta = clampedServer - expected
        val intervalJumped = currentInterval < lastServerInterval || currentInterval > lastServerInterval + 1
        val movedBackward = clampedServer < lastServerPosition - BACKWARD_SEEK_EPSILON
        val largeGap = abs(delta) > SNAP_THRESHOLD_SEC

        if (intervalJumped || movedBackward || largeGap) {
            this.anchorPosition = clampedServer
            this.anchorTimeNs = nowNanos
            this.lastTickNs = nowNanos
            this.position = clampedServer
        } else {
            this.anchorPosition = (expected + delta * DRIFT_BLEND).coerceIn(0.0, maxPosition)
            this.anchorTimeNs = nowNanos
        }
        this.lastServerInterval = currentInterval
        this.lastServerPosition = clampedServer
    }

    fun tick(nowNanos: Long): Double {
        if (!advancing || completed) {
            lastTickNs = nowNanos
            return position
        }
        val dt = ((nowNanos - lastTickNs).coerceAtLeast(0L)) / 1e9
        lastTickNs = nowNanos
        if (dt <= 0.0) return position

        val target = expectedPosition(nowNanos)
        val basePos = position + dt
        val gap = target - basePos
        val alpha = 1.0 - exp(-EASE_RATE * dt)
        val rawCorrection = gap * alpha
        val correction = if (rawCorrection < 0.0) {
            max(rawCorrection, -MAX_NEGATIVE_CORRECTION_RATE * dt)
        } else {
            rawCorrection
        }
        position = (basePos + correction).coerceIn(0.0, maxPosition)
        return position
    }
}
