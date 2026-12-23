package com.precor.treadmill.ble

import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.delay
import android.os.SystemClock
import com.precor.treadmill.data.local.GpxParser
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.*
import okhttp3.MultipartBody
import okio.Buffer

/**
 * BLE-native implementation of [TreadmillApi] routing:
 * - **Bucket B** (workouts, history, user, profiles, avatars, GPX) to [LocalTreadmillStore] + [GpxParser],
 *   pushing loaded/resumed programs and weight updates to the board via [BleTreadmillEngine]
 * - **Bucket C** (status, motion, program control, HRM, log) to [BleTreadmillEngine]
 */
class BleTreadmillApi(
    private val engine: BleTreadmillEngine,
    private val store: LocalTreadmillStore,
    private val timelineState: ActiveRunTimelineState = ActiveRunTimelineState(),
    private val nowMs: () -> Long = { runCatching { SystemClock.elapsedRealtime() }.getOrElse { System.nanoTime() / 1_000_000L } },
) : TreadmillApi {
    private companion object {
        const val SESSION_END_POLL_MS = 50L
    }

    override val revision = store.revision
    override val walker = store.walker

    // --- Bucket C: Status & Control ---

    override suspend fun getStatus(): StatusMessage = engine.currentStatus()

    override suspend fun setSpeed(request: SpeedRequest): StatusMessage =
        engine.setSpeed(request.value)

    override suspend fun setIncline(request: InclineRequest): StatusMessage =
        engine.setIncline(request.value)

    override suspend fun setEmulate(request: EmulateRequest): StatusMessage =
        engine.setEmulate(request.enabled)

    override suspend fun setProxy(request: ProxyRequest): StatusMessage =
        if (request.enabled) engine.setProxy() else engine.setEmulate(true)

    /**
     * Reset over Bluetooth: end the program, paused or not, and stop the belt, then clear a latched
     * relay fault. The board's RESET_FAULT only clears a fault and refuses when none is latched, so it
     * is sent only when a fresh read of the board shows one, and a fault that won't clear fails the reset.
     * The program stays loaded: the protocol has no unload.
     */
    override suspend fun reset(): GenericOkResponse {
        engine.stopProgram()
        if (engine.readFaultLatched()) engine.resetFault()
        return GenericOkResponse(ok = true)
    }

    // --- Bucket C: Programs ---

    override suspend fun getProgram(): ProgramMessage =
        engine.currentProgram().let { cur ->
            if (cur.program != null) cur else runCatching { engine.fetchProgramFromBoard() }.getOrDefault(cur)
        }

    override suspend fun loadProgram(program: Program): ProgramMessage {
        val user = store.getUser()
        // Commit first: a board refusal throws here, before any local history is touched.
        val loaded = engine.pushAndCommitProgram(
            program = program,
            action = TreddyBleProtocol.ProgCommitAction.LOAD,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        afterCommit { store.recordProgramLoaded(program) }
        return loaded
    }

    override suspend fun startProgram(): ProgramMessage = engine.startLoadedProgram()

    override suspend fun startProgramWithBody(program: Program): ProgramMessage {
        val user = store.getUser()
        val action = if (engine.currentProgram().running) {
            TreddyBleProtocol.ProgCommitAction.REPLACE_ACTIVE
        } else {
            TreddyBleProtocol.ProgCommitAction.START
        }
        return engine.pushAndCommitProgram(
            program = program,
            action = action,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
    }

    override suspend fun quickStart(request: QuickStartRequest): GenericOkResponse {
        val user = store.getUser()
        val started = engine.quickStart(
            speed = request.speed,
            incline = request.incline,
            durationMinutes = request.durationMinutes,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        afterCommit { store.clearHistoryActive() }
        return started
    }

    override suspend fun adjustDuration(request: AdjustDurationRequest): ProgramMessage =
        engine.intervalOp(TreddyBleProtocol.IntervalSubOp.ADJUST_DURATION, request.deltaSeconds)

    override suspend fun stopProgram(): ProgramMessage = engine.stopProgram()

    override suspend fun pauseProgram(action: String?): ProgramMessage = engine.pauseProgram(action)

    override suspend fun skipInterval(): ProgramMessage =
        engine.intervalOp(TreddyBleProtocol.IntervalSubOp.SKIP)

    override suspend fun prevInterval(): ProgramMessage =
        engine.intervalOp(TreddyBleProtocol.IntervalSubOp.PREV)

    override suspend fun extendInterval(request: ExtendRequest): ProgramMessage =
        engine.intervalOp(TreddyBleProtocol.IntervalSubOp.EXTEND, request.seconds)

    // --- Bucket B: History (+ board sync) ---

    override suspend fun getHistory(): List<HistoryEntry> = store.getHistory()

    override suspend fun loadFromHistory(id: String): LoadHistoryResponse {
        val entry = store.getHistoryById(id)
            ?: return LoadHistoryResponse(ok = false, error = "History entry not found")
        val prog = entry.program
            ?: return LoadHistoryResponse(ok = false, error = "History entry has no program")
        val user = store.getUser()
        engine.pushAndCommitProgram(
            program = prog,
            action = TreddyBleProtocol.ProgCommitAction.LOAD,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        afterCommit { store.markHistoryActive(entry.id, walkedSec = 0.0) }
        return LoadHistoryResponse(ok = true, program = prog)
    }

    override suspend fun resumeFromHistory(id: String): ProgramMessage {
        val slice = store.buildResumeSlice(id)
            ?: throw IllegalStateException("History entry not resumable: $id")
        val user = store.getUser()
        // Nothing touches the timeline until the board accepts the program, so a refusal leaves it
        // exactly as it was. The post-commit install is fenced by the revision seen before the
        // commit: a Stop, Quick Start or another load that cleared the timeline meanwhile wins.
        // beginMutation makes this resume's revision unique: of two overlapping resumes the later wins.
        val revision = timelineState.beginMutation()
        val started = engine.pushAndCommitProgram(
            program = slice.remainingProgram,
            action = TreddyBleProtocol.ProgCommitAction.START,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        if (slice.walkedPrefix.isNotEmpty()) {
            timelineState.installSpliceIfRevision(
                revision = revision,
                prefix = slice.walkedPrefix,
                futureProgram = slice.remainingProgram,
                nowMs = nowMs(),
                paused = false,
            )
        } else {
            timelineState.clearIfRevision(revision)
        }
        afterCommit { store.markHistoryActive(slice.entry.id, walkedSec = slice.walkedPrefix.sumOf { it.duration }) }
        return started
    }

    // --- Bucket B: Workouts (+ board sync) ---

    override suspend fun getWorkouts(): List<SavedWorkout> = store.getWorkouts()

    override suspend fun saveWorkout(request: SaveWorkoutRequest): SaveWorkoutResponse =
        store.saveWorkout(request)

    override suspend fun renameWorkout(id: String, request: RenameWorkoutRequest): GenericOkResponse =
        store.renameWorkout(id, request.name)

    override suspend fun deleteWorkout(id: String): GenericOkResponse =
        store.deleteWorkout(id)

    override suspend fun loadWorkout(id: String): LoadHistoryResponse {
        val workout = store.getWorkoutById(id)
            ?: return LoadHistoryResponse(ok = false, error = "Workout not found")
        val prog = workout.program
            ?: return LoadHistoryResponse(ok = false, error = "Workout has no program")
        val user = store.getUser()
        // Commit first; usage stats and history change only once the board accepted the load.
        engine.pushAndCommitProgram(
            program = prog,
            action = TreddyBleProtocol.ProgCommitAction.LOAD,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        // Independent steps: one failing must not skip the other.
        afterCommit { store.markWorkoutUsed(id) }
        afterCommit { store.recordProgramLoaded(prog, prompt = workout.prompt.ifBlank { null }) }
        return LoadHistoryResponse(ok = true, program = prog)
    }

    // --- Bucket B: GPX (+ board sync) ---

    override suspend fun uploadGpx(file: MultipartBody.Part): GpxUploadResponse {
        val bytes = readPartBytes(file)
        val parsed = GpxParser.parse(bytes)
        val prog = parsed.getOrElse { err ->
            return GpxUploadResponse(ok = false, error = err.message ?: "Invalid GPX")
        }
        val user = store.getUser()
        engine.pushAndCommitProgram(
            program = prog,
            action = TreddyBleProtocol.ProgCommitAction.LOAD,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        afterCommit { store.recordProgramLoaded(prog) }
        return GpxUploadResponse(ok = true, program = prog)
    }

    // --- Bucket C: HRM ---

    override suspend fun selectHrmDevice(request: HrmSelectRequest): GenericOkResponse =
        engine.hrmOp(TreddyBleProtocol.HrmSubOp.SELECT, request.address)

    override suspend fun forgetHrmDevice(): GenericOkResponse =
        engine.hrmOp(TreddyBleProtocol.HrmSubOp.FORGET)

    override suspend fun scanHrmDevices(): GenericOkResponse =
        engine.hrmOp(TreddyBleProtocol.HrmSubOp.SCAN)

    // --- Bucket B: User & Profiles (+ board SetUserMetrics sync) ---

    override suspend fun getUser(): UserProfile = store.getUser()

    override suspend fun updateUser(request: UpdateUserRequest): UserProfile {
        val updated = store.updateUser(request)
        if (engine.connected.value) {
            runCatching { engine.setUserMetrics(updated.weightLbs, updated.vestLbs) }
        }
        return updated
    }

    override suspend fun getProfiles(): List<Profile> = store.getProfiles()

    override suspend fun createProfile(request: CreateProfileRequest): Profile =
        store.createProfile(request)

    override suspend fun selectProfile(request: SelectProfileRequest): GenericOkResponse {
        val res = store.selectProfile(request.id)
        if (res.ok) sendActiveMetrics()
        return res
    }

    override suspend fun getActiveProfile(): ActiveProfileResponse = store.getActiveProfile()

    /** The board counts calories from the active person's weight and vest. */
    private suspend fun sendActiveMetrics() {
        if (!engine.connected.value) return
        val user = store.getUser()
        runCatching { engine.setUserMetrics(user.weightLbs, user.vestLbs) }
    }

    override suspend fun startGuest(): GenericOkResponse {
        val res = store.startGuest()
        if (res.ok) sendActiveMetrics()
        return res
    }

    override suspend fun awaitSessionEnd(timeoutMs: Long): Boolean {
        withTimeoutOrNull(timeoutMs) {
            while (store.sessionUnfinished && engine.connected.value) delay(SESSION_END_POLL_MS)
        }
        return !store.sessionLive.value
    }

    override suspend fun updateProfile(id: String, request: UpdateProfileRequest): Profile {
        val updated = store.updateProfile(id, request)
        val active = store.getActiveProfile().profile
        if (active?.id == id && engine.connected.value) {
            runCatching {
                engine.setUserMetrics(updated.weightLbs.toInt(), updated.vestLbs.toInt())
            }
        }
        return updated
    }

    override suspend fun deleteProfile(id: String): GenericOkResponse {
        val wasActive = store.getActiveProfile().profile?.id == id
        val res = store.deleteProfile(id)
        if (res.ok && wasActive) sendActiveMetrics()
        return res
    }

    override suspend fun convertGuest(request: ConvertGuestRequest): Profile =
        store.convertGuest(request).also { sendActiveMetrics() }

    override suspend fun uploadAvatar(id: String, file: MultipartBody.Part): GenericOkResponse =
        store.saveAvatar(id, readPartBytes(file))

    override suspend fun deleteAvatar(id: String): GenericOkResponse = store.deleteAvatar(id)

    // --- Bucket C: Log ---

    override suspend fun getLog(lines: Int): LogResponse = engine.fetchLog(lines)

    private fun readPartBytes(part: MultipartBody.Part): ByteArray {
        val buf = Buffer()
        part.body.writeTo(buf)
        return buf.readByteArray()
    }

    /**
     * Local bookkeeping after the board accepted a load. The board is authoritative, so a failed
     * history write must not turn an accepted load into a failed one.
     */
    private inline fun afterCommit(block: () -> Unit) {
        try {
            block()
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            // No app-wide non-blocking error channel reaches this layer (toasts live in TreadmillViewModel), so log only.
            runCatching { android.util.Log.w("BleTreadmillApi", "Couldn't save this workout to history; the board accepted it", e) }
        }
    }
}
