package com.precor.treadmill.ble

import android.os.SystemClock
import com.precor.treadmill.data.local.GpxParser
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.*
import okhttp3.MultipartBody
import okio.Buffer
import retrofit2.Call
import retrofit2.Callback
import retrofit2.Response

/**
 * BLE-native implementation of [TreadmillApi] routing:
 * - **Bucket B** (workouts, history, user, profiles, avatars, GPX) to [LocalTreadmillStore] + [GpxParser],
 *   pushing loaded/resumed programs and weight updates to the board via [BleTreadmillEngine]
 * - **Bucket C** (status, motion, program control, HRM, log) to [BleTreadmillEngine]
 * - **Bucket A** (already offboarded AI/Voice config) locally with `coachOffboarded = true`
 */
class BleTreadmillApi(
    private val engine: BleTreadmillEngine,
    private val store: LocalTreadmillStore,
    private val timelineState: ActiveRunTimelineState = ActiveRunTimelineState(),
    private val nowMs: () -> Long = { runCatching { SystemClock.elapsedRealtime() }.getOrElse { System.nanoTime() / 1_000_000L } },
) : TreadmillApi {

    // --- Bucket C: Status & Control ---

    override suspend fun pingBanner(): BannerResponse =
        BannerResponse(service = "treddy-ble:${engine.transportLabel}")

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
     * Unlike the server's /api/reset, the program stays loaded: the protocol has no unload.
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

    override suspend fun generateProgram(request: GenerateRequest): GenerateResponse =
        GenerateResponse(ok = false, error = "AI workout generation runs directly on tablet")

    override suspend fun loadProgram(program: Program): ProgramMessage {
        val user = store.getUser()
        store.recordProgramLoaded(program)
        return engine.pushAndCommitProgram(
            program = program,
            action = TreddyBleProtocol.ProgCommitAction.LOAD,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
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
        store.clearHistoryActive()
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
        store.markHistoryActive(entry.id, walkedSec = 0.0)
        return LoadHistoryResponse(ok = true, program = prog)
    }

    override suspend fun resumeFromHistory(id: String): ProgramMessage {
        val slice = store.buildResumeSlice(id)
            ?: throw IllegalStateException("History entry not resumable: $id")
        val user = store.getUser()
        if (slice.walkedPrefix.isNotEmpty()) {
            val projected = timelineState.installSplice(
                prefix = slice.walkedPrefix,
                futureProgram = slice.remainingProgram,
                nowMs = nowMs(),
                paused = false,
            )
            timelineState.notifyProgramModified(projected)
        }
        val started = engine.pushAndCommitProgram(
            program = slice.remainingProgram,
            action = TreddyBleProtocol.ProgCommitAction.START,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        store.markHistoryActive(slice.entry.id, walkedSec = slice.walkedPrefix.sumOf { it.duration })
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
        val workout = store.markWorkoutUsed(id)
            ?: return LoadHistoryResponse(ok = false, error = "Workout not found")
        val prog = workout.program
            ?: return LoadHistoryResponse(ok = false, error = "Workout has no program")
        val user = store.getUser()
        store.recordProgramLoaded(prog, prompt = workout.prompt.ifBlank { null })
        engine.pushAndCommitProgram(
            program = prog,
            action = TreddyBleProtocol.ProgCommitAction.LOAD,
            weightLbs = user.weightLbs,
            vestLbs = user.vestLbs,
        )
        return LoadHistoryResponse(ok = true, program = prog)
    }

    // --- Bucket B: GPX (+ board sync) ---

    override suspend fun uploadGpx(file: MultipartBody.Part): GpxUploadResponse {
        val bytes = readPartBytes(file)
        val parsed = GpxParser.parse(bytes)
        val prog = parsed.getOrElse { err ->
            return GpxUploadResponse(ok = false, error = err.message ?: "Invalid GPX")
        }
        store.recordProgramLoaded(prog)
        val user = store.getUser()
        runCatching {
            engine.pushAndCommitProgram(
                program = prog,
                action = TreddyBleProtocol.ProgCommitAction.LOAD,
                weightLbs = user.weightLbs,
                vestLbs = user.vestLbs,
            )
        }
        return GpxUploadResponse(ok = true, program = prog)
    }

    // --- Bucket A: Offboarded AI/Voice routes ---

    override suspend fun sendChat(request: ChatRequest): Response<ChatResponse> =
        Response.success(ChatResponse(text = "AI Coach runs directly on tablet in BLE mode."))

    override suspend fun sendVoiceChat(request: VoiceChatRequest): ChatResponse =
        ChatResponse(text = "Voice AI runs directly on tablet in BLE mode.")

    override suspend fun extractIntent(request: ExtractIntentRequest): ExtractIntentResponse =
        ExtractIntentResponse()

    override suspend fun requestTts(request: TtsRequest): TtsResponse =
        TtsResponse(ok = false, error = "TTS runs locally on tablet")

    override fun execToolCall(request: ToolCallRequest): Call<ToolCallResponse> =
        unsupportedCall("Tool calls execute directly via TreadmillToolExecutor in BLE mode")

    override fun execMotionToolCall(request: ToolCallRequest): Call<ToolCallResponse> =
        unsupportedCall("Motion tool calls execute directly via TreadmillToolExecutor in BLE mode")

    override fun execStopToolCall(request: ToolCallRequest): Call<ToolCallResponse> =
        unsupportedCall("Stop tool calls execute directly via TreadmillToolExecutor in BLE mode")

    // --- Bucket C: HRM ---

    override suspend fun getHrmStatus(): HrmStatusResponse = engine.fetchHrmStatus()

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
        if (res.ok && engine.connected.value) {
            val user = store.getUser()
            runCatching { engine.setUserMetrics(user.weightLbs, user.vestLbs) }
        }
        return res
    }

    override suspend fun getActiveProfile(): ActiveProfileResponse = store.getActiveProfile()

    override suspend fun startGuest(): GenericOkResponse = store.startGuest()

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

    override suspend fun deleteProfile(id: String): GenericOkResponse = store.deleteProfile(id)

    override suspend fun convertGuest(request: ConvertGuestRequest): Profile =
        store.convertGuest(request)

    override suspend fun uploadAvatar(id: String, file: MultipartBody.Part): GenericOkResponse =
        store.saveAvatar(id, readPartBytes(file))

    override suspend fun deleteAvatar(id: String): GenericOkResponse = store.deleteAvatar(id)

    // --- Bucket C / A: Log & Config ---

    override suspend fun getLog(lines: Int): LogResponse = engine.fetchLog(lines)

    override suspend fun getConfig(): AppConfig = AppConfig(coachOffboarded = true)

    override suspend fun getVoicePrompt(id: String): VoicePromptResponse =
        VoicePromptResponse(prompt = "")

    private fun readPartBytes(part: MultipartBody.Part): ByteArray {
        val buf = Buffer()
        part.body.writeTo(buf)
        return buf.readByteArray()
    }

    private fun unsupportedCall(error: String): Call<ToolCallResponse> = object : Call<ToolCallResponse> {
        override fun execute(): Response<ToolCallResponse> =
            Response.success(ToolCallResponse(ok = false, error = error))
        override fun enqueue(callback: Callback<ToolCallResponse>) {
            callback.onResponse(this, execute())
        }
        override fun isExecuted(): Boolean = false
        override fun cancel() {}
        override fun isCanceled(): Boolean = false
        override fun clone(): Call<ToolCallResponse> = this
        override fun request(): okhttp3.Request = okhttp3.Request.Builder().url("http://ble.local/api/tool").build()
        override fun timeout(): okio.Timeout = okio.Timeout.NONE
    }
}
