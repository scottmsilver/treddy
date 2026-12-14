package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Result of splitting a currently running projected workout at "now".
 */
data class ProgramSplitPoint(
    val walkedPrefix: List<Interval>,
    val prefixDurationSec: Double,
    val rawRemainingSec: Int,
    val remainingProgramSec: Int,
    val hadUpcomingStages: Boolean,
)

/**
 * Restored schedule built when the user taps "Keep stages" on the 2B screen-override pill.
 */
data class KeepStagesPlan(
    val walkedPrefix: List<Interval>,
    val futureProgram: Program,
)

/**
 * Thread-safe, per-run timeline splicer and 2B screen-override schedule backup.
 *
 * When a running workout is modified or flattened mid-run, the tablet sends ONLY
 * the future intervals from "now" onward to `POST /api/program/start` (so Esp32Tap keeps the
 * belt moving continuously under one run record without hitting `MAX_INTERVALS` or restarting
 * at interval 0), while this holder seamlessly prepends the already-walked intervals onto
 * incoming `/ws` `ProgramMessage` snapshots for the Ridgeline trail, minimap, timer, and coach.
 */
class ActiveRunTimelineState {
    companion object {
        const val MAX_BOARD_INTERVALS = 24
        const val MIN_FUTURE_INTERVAL_SEC = 10
        const val MAX_PREFIX_INTERVALS = 32
        const val STALE_FRAME_GRACE_MS = 3_000L
        const val DEFAULT_BANNER_TTL_MS = 10_000L
        private const val MAX_INTERVAL_NAME_LEN = 16

        fun holdIntervalName(speedMph: Double, inclinePct: Double): String {
            val incStr = if (abs(inclinePct - inclinePct.roundToInt()) < 0.05) {
                "${inclinePct.roundToInt()}%"
            } else {
                "%.1f%%".format(inclinePct)
            }
            val spdStr = "%.1f".format(speedMph)
            return "Hold $spdStr@$incStr".take(MAX_INTERVAL_NAME_LEN)
        }

        fun splitAtNow(projected: ProgramMessage): ProgramSplitPoint {
            val intervals = projected.program?.intervals.orEmpty()
            if (intervals.isEmpty()) {
                return ProgramSplitPoint(
                    walkedPrefix = emptyList(),
                    prefixDurationSec = 0.0,
                    rawRemainingSec = 0,
                    remainingProgramSec = MIN_FUTURE_INTERVAL_SEC,
                    hadUpcomingStages = false,
                )
            }
            val curIdx = projected.currentInterval.coerceIn(0, intervals.lastIndex)
            val curIv = intervals[curIdx]
            val curDur = curIv.duration.coerceAtLeast(0.0)
            val ranSec = projected.intervalElapsed.coerceIn(0.0, curDur).roundToInt()

            val prefix = mutableListOf<Interval>()
            for (i in 0 until curIdx) {
                val iv = intervals[i]
                if (iv.duration >= 1.0) {
                    appendMergedPrefix(prefix, iv.copy(duration = iv.duration.roundToInt().toDouble()))
                }
            }
            if (ranSec >= 1) {
                appendMergedPrefix(prefix, curIv.copy(duration = ranSec.toDouble()))
            }
            while (prefix.size > MAX_PREFIX_INTERVALS) {
                val first = prefix.removeAt(0)
                val second = prefix.removeAt(0)
                prefix.add(0, second.copy(duration = first.duration + second.duration))
            }

            val curRemaining = (curDur - ranSec).coerceAtLeast(0.0)
            val upcomingSum = intervals.drop(curIdx + 1).sumOf { it.duration.coerceAtLeast(0.0) }
            val rawRemaining = (curRemaining + upcomingSum).roundToInt().coerceAtLeast(0)
            val totalRemainingSec = rawRemaining.coerceAtLeast(MIN_FUTURE_INTERVAL_SEC)
            return ProgramSplitPoint(
                walkedPrefix = prefix.toList(),
                prefixDurationSec = prefix.sumOf { it.duration },
                rawRemainingSec = rawRemaining,
                remainingProgramSec = totalRemainingSec,
                hadUpcomingStages = curIdx < intervals.lastIndex,
            )
        }

        private fun appendMergedPrefix(list: MutableList<Interval>, next: Interval) {
            val prev = list.lastOrNull()
            if (prev != null &&
                abs(prev.speed - next.speed) < 0.05 &&
                abs(prev.incline - next.incline) < 0.25
            ) {
                list[list.lastIndex] = prev.copy(duration = prev.duration + next.duration)
            } else {
                list.add(next)
            }
        }
    }

    private data class SavedScheduleBackup(
        val programName: String,
        val originalIntervals: List<Interval>,
        val stageIndex: Int,
        var expiresAtMs: Long,
    )

    class SpliceSnapshot internal constructor(
        internal val prefixIntervals: List<Interval>,
        internal val prefixDurationSec: Double,
        internal val expectedBoardName: String?,
        internal val expectedBoardIntervalCount: Int,
        internal val expectedBoardFirstIntervalName: String,
        internal val expectedBoardFirstSpeed: Double,
        internal val expectedBoardFirstIncline: Double,
        internal val expectedBoardManual: Boolean,
        internal val boardConfirmed: Boolean,
        internal val installedAtMs: Long,
        internal val lastProjected: ProgramMessage?,
    )

    private val lock = Any()
    private val mutationRevision = AtomicLong(0L)
    private val _programModified = MutableSharedFlow<ProgramMessage>(extraBufferCapacity = 4)
    val programModified: SharedFlow<ProgramMessage> = _programModified.asSharedFlow()

    private var prefixIntervals: List<Interval> = emptyList()
    private var prefixDurationSec: Double = 0.0
    private var expectedBoardName: String? = null
    private var expectedBoardIntervalCount: Int = 0
    private var expectedBoardFirstIntervalName: String = ""
    private var expectedBoardFirstSpeed: Double = 0.0
    private var expectedBoardFirstIncline: Double = 0.0
    private var expectedBoardManual: Boolean = false
    private var boardConfirmed: Boolean = false
    private var installedAtMs: Long = 0L
    private var lastProjected: ProgramMessage? = null
    private var savedBackup: SavedScheduleBackup? = null

    fun currentRevision(): Long = mutationRevision.get()

    fun beginMutation(): Long = mutationRevision.incrementAndGet()

    fun snapshot(): SpliceSnapshot = synchronized(lock) {
        SpliceSnapshot(
            prefixIntervals = prefixIntervals,
            prefixDurationSec = prefixDurationSec,
            expectedBoardName = expectedBoardName,
            expectedBoardIntervalCount = expectedBoardIntervalCount,
            expectedBoardFirstIntervalName = expectedBoardFirstIntervalName,
            expectedBoardFirstSpeed = expectedBoardFirstSpeed,
            expectedBoardFirstIncline = expectedBoardFirstIncline,
            expectedBoardManual = expectedBoardManual,
            boardConfirmed = boardConfirmed,
            installedAtMs = installedAtMs,
            lastProjected = lastProjected,
        )
    }

    fun rollbackIfRevision(revision: Long, previous: SpliceSnapshot) = synchronized(lock) {
        if (mutationRevision.get() != revision) return@synchronized
        prefixIntervals = previous.prefixIntervals
        prefixDurationSec = previous.prefixDurationSec
        expectedBoardName = previous.expectedBoardName
        expectedBoardIntervalCount = previous.expectedBoardIntervalCount
        expectedBoardFirstIntervalName = previous.expectedBoardFirstIntervalName
        expectedBoardFirstSpeed = previous.expectedBoardFirstSpeed
        expectedBoardFirstIncline = previous.expectedBoardFirstIncline
        expectedBoardManual = previous.expectedBoardManual
        boardConfirmed = previous.boardConfirmed
        installedAtMs = previous.installedAtMs
        lastProjected = previous.lastProjected
    }

    fun notifyProgramModified(projected: ProgramMessage) {
        _programModified.tryEmit(projected)
    }

    fun clear() = synchronized(lock) {
        mutationRevision.incrementAndGet()
        clearLocked()
    }

    fun clearBackup() = synchronized(lock) {
        savedBackup = null
    }

    fun hasActiveBackup(nowMs: Long): Boolean = synchronized(lock) {
        val b = savedBackup ?: return@synchronized false
        if (nowMs >= b.expiresAtMs) {
            savedBackup = null
            false
        } else {
            true
        }
    }

    fun installSplice(
        prefix: List<Interval>,
        futureProgram: Program,
        nowMs: Long,
        paused: Boolean = false,
    ): ProgramMessage = synchronized(lock) {
        val firstFuture = futureProgram.intervals.firstOrNull()
        val isManual = futureProgram.manual == true
        prefixIntervals = prefix
        prefixDurationSec = prefix.sumOf { it.duration.coerceAtLeast(0.0) }
        expectedBoardName = futureProgram.name
        expectedBoardIntervalCount = futureProgram.intervals.size
        expectedBoardFirstIntervalName = firstFuture?.name.orEmpty()
        expectedBoardFirstSpeed = firstFuture?.speed ?: 0.0
        expectedBoardFirstIncline = firstFuture?.incline ?: 0.0
        expectedBoardManual = isManual
        boardConfirmed = false
        installedAtMs = nowMs

        val futureDur = futureProgram.intervals.sumOf { it.duration.coerceAtLeast(0.0) }
        val projected = ProgramMessage(
            program = futureProgram.copy(
                intervals = prefixIntervals + futureProgram.intervals,
                manual = isManual,
            ),
            running = true,
            paused = paused,
            completed = false,
            currentInterval = prefixIntervals.size,
            intervalElapsed = 0.0,
            totalElapsed = prefixDurationSec,
            totalDuration = prefixDurationSec + futureDur,
        )
        lastProjected = projected
        projected
    }

    fun project(raw: ProgramMessage, nowMs: Long): ProgramMessage = synchronized(lock) {
        val expName = expectedBoardName ?: return@synchronized raw
        if (!raw.running && !raw.paused && !raw.completed) {
            clearLocked()
            return@synchronized raw
        }
        val rawProg = raw.program
        // Strictly idempotent: if caller already passed a projected ProgramMessage (e.g.
        // VoiceViewModel.latestProgramMessage forwarded from TreadmillViewModel._program),
        // return it unchanged rather than double-prepending or falsely clearing the splice.
        val alreadyProjectedMatch = prefixIntervals.isNotEmpty() &&
            rawProg != null &&
            rawProg.name == expName &&
            (if (expectedBoardManual) {
                rawProg.manual == true && rawProg.intervals.size >= prefixIntervals.size + expectedBoardIntervalCount
            } else {
                rawProg.intervals.size == prefixIntervals.size + expectedBoardIntervalCount &&
                    rawProg.intervals.getOrNull(prefixIntervals.size)?.let { iv ->
                        iv.name == expectedBoardFirstIntervalName &&
                            abs(iv.speed - expectedBoardFirstSpeed) < 0.05 &&
                            abs(iv.incline - expectedBoardFirstIncline) < 0.25
                    } == true
            }) &&
            prefixIntervals.indices.all { i ->
                val a = rawProg.intervals[i]
                val b = prefixIntervals[i]
                a.name == b.name && abs(a.duration - b.duration) < 0.5
            }
        if (alreadyProjectedMatch) {
            lastProjected = raw
            return@synchronized raw
        }

        val firstRaw = rawProg?.intervals?.firstOrNull()
        val firstIntervalMatches = firstRaw != null &&
            firstRaw.name == expectedBoardFirstIntervalName &&
            abs(firstRaw.speed - expectedBoardFirstSpeed) < 0.05 &&
            abs(firstRaw.incline - expectedBoardFirstIncline) < 0.25
        val matches = rawProg != null &&
            rawProg.name == expName &&
            firstIntervalMatches &&
            if (expectedBoardManual) {
                rawProg.manual == true && rawProg.intervals.size >= expectedBoardIntervalCount
            } else {
                rawProg.intervals.size == expectedBoardIntervalCount
            }

        if (matches) {
            val matchedProg = rawProg!!
            boardConfirmed = true
            val rawTotalDur = if (raw.totalDuration > 0.0) {
                raw.totalDuration
            } else {
                matchedProg.intervals.sumOf { it.duration.coerceAtLeast(0.0) }
            }
            val combinedIntervals = prefixIntervals + matchedProg.intervals
            val clampedRawIv = raw.currentInterval.coerceIn(0, (matchedProg.intervals.size - 1).coerceAtLeast(0))
            val projected = raw.copy(
                program = matchedProg.copy(
                    intervals = combinedIntervals,
                    manual = expectedBoardManual,
                ),
                currentInterval = (prefixIntervals.size + clampedRawIv)
                    .coerceIn(0, (combinedIntervals.size - 1).coerceAtLeast(0)),
                totalElapsed = prefixDurationSec + raw.totalElapsed,
                totalDuration = prefixDurationSec + rawTotalDur,
            )
            lastProjected = projected
            return@synchronized projected
        }

        val elapsedSinceInstall = nowMs - installedAtMs
        if (!boardConfirmed && elapsedSinceInstall in 0..STALE_FRAME_GRACE_MS) {
            val cached = lastProjected
            if (cached != null) {
                return@synchronized cached.copy(running = raw.running, paused = raw.paused)
            }
            return@synchronized raw
        }

        // External program loaded/started on the board — drop stale splice & backup.
        clearLocked()
        raw
    }

    /**
     * Captures the pre-flatten upcoming stages for 2B screen overrides.
     * Returns true when a "Keep stages" pill should be shown (either newly captured or refreshed
     * within an active multi-tap override window).
     */
    fun captureBackupIfNeeded(
        projected: ProgramMessage,
        nowMs: Long,
        bannerTtlMs: Long = DEFAULT_BANNER_TTL_MS,
    ): Boolean = synchronized(lock) {
        val prog = projected.program ?: return@synchronized false
        if (!projected.running || projected.paused || prog.manual == true) return@synchronized false

        val existing = savedBackup
        if (existing != null && nowMs < existing.expiresAtMs) {
            existing.expiresAtMs = nowMs + bannerTtlMs
            return@synchronized true
        }
        savedBackup = null

        val intervals = prog.intervals
        if (intervals.isEmpty()) return@synchronized false
        val curIdx = projected.currentInterval.coerceIn(0, intervals.lastIndex)
        if (curIdx >= intervals.lastIndex) return@synchronized false

        savedBackup = SavedScheduleBackup(
            programName = prog.name,
            originalIntervals = intervals,
            stageIndex = curIdx,
            expiresAtMs = nowMs + bannerTtlMs,
        )
        true
    }

    /**
     * Restores the backed-up upcoming stages ahead of "now", subtracting any elapsed time
     * across stage boundaries and keeping the user's new speed/incline only on the stage
     * where the override occurred. Returns null if the backup has expired or no time remains.
     */
    fun consumeBackupForKeepStages(
        currentProjected: ProgramMessage,
        currentSpeedMph: Double,
        currentInclinePct: Double,
        nowMs: Long,
    ): KeepStagesPlan? = synchronized(lock) {
        val backup = savedBackup ?: return@synchronized null
        savedBackup = null
        if (nowMs >= backup.expiresAtMs) return@synchronized null

        val split = splitAtNow(currentProjected)
        val nowElapsed = split.prefixDurationSec

        // Locate the actual original stage covering `nowElapsed` across `backup.originalIntervals`.
        var cursor = 0.0
        var locatedIdx = -1
        var elapsedInStage = 0.0
        for (i in backup.originalIntervals.indices) {
            val dur = backup.originalIntervals[i].duration.coerceAtLeast(0.0)
            if (nowElapsed < cursor + dur) {
                locatedIdx = i
                elapsedInStage = (nowElapsed - cursor).coerceAtLeast(0.0)
                break
            }
            cursor += dur
        }
        if (locatedIdx < 0) return@synchronized null

        val locatedIv = backup.originalIntervals[locatedIdx]
        val remInLocated = (locatedIv.duration - elapsedInStage).roundToInt()
        val subsequent = backup.originalIntervals.drop(locatedIdx + 1)
            .filter { it.duration >= 1.0 }
            .map { iv ->
                iv.copy(
                    duration = iv.duration.roundToInt().coerceAtLeast(MIN_FUTURE_INTERVAL_SEC).toDouble(),
                )
            }

        val futureIntervals = mutableListOf<Interval>()
        if (remInLocated >= 1) {
            val keepOverrideOnThisStage = locatedIdx == backup.stageIndex
            futureIntervals += locatedIv.copy(
                name = locatedIv.name.ifBlank { holdIntervalName(currentSpeedMph, currentInclinePct) }
                    .take(MAX_INTERVAL_NAME_LEN),
                duration = remInLocated.coerceAtLeast(MIN_FUTURE_INTERVAL_SEC).toDouble(),
                speed = if (keepOverrideOnThisStage) currentSpeedMph else locatedIv.speed,
                incline = if (keepOverrideOnThisStage) currentInclinePct else locatedIv.incline,
            )
        }
        futureIntervals += subsequent
        if (futureIntervals.isEmpty()) return@synchronized null

        KeepStagesPlan(
            walkedPrefix = split.walkedPrefix,
            futureProgram = Program(
                name = backup.programName,
                manual = false,
                intervals = futureIntervals.take(MAX_BOARD_INTERVALS),
            ),
        )
    }

    private fun clearLocked() {
        prefixIntervals = emptyList()
        prefixDurationSec = 0.0
        expectedBoardName = null
        expectedBoardIntervalCount = 0
        expectedBoardFirstIntervalName = ""
        expectedBoardFirstSpeed = 0.0
        expectedBoardFirstIncline = 0.0
        expectedBoardManual = false
        boardConfirmed = false
        installedAtMs = 0L
        lastProjected = null
        savedBackup = null
    }
}

/**
 * Replaces and starts a running workout atomically via `POST /api/program/start` with body
 * (zero belt stop or session split on Esp32Tap & updated Python server).
 *
 * Fail-closed on transport errors, HTTP rejections, timeouts, and CancellationException so a
 * concurrent STOP/Pause is never overridden by an unfenced `loadProgram` + `startProgram` retry.
 * Only falls back when `startProgramWithBody` returns null (legacy unit-test `Proxy` double)
 * and `isStale()` is still false before every call.
 */
suspend fun replaceRunningProgramAtomically(
    api: TreadmillApi,
    futureProgram: Program,
    isStale: () -> Boolean = { false },
): ProgramMessage? {
    if (isStale()) return null
    val direct: ProgramMessage? = try {
        api.startProgramWithBody(futureProgram)
    } catch (e: CancellationException) {
        throw e
    }
    if (direct != null) {
        return direct
    }
    // Legacy JVM Proxy mock that did not implement `startProgramWithBody`: fence every step.
    if (isStale()) return null
    api.loadProgram(futureProgram)
    if (isStale()) return null
    return api.startProgram()
}
