package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import okhttp3.MultipartBody

private val UNCHANGING: StateFlow<Int> = MutableStateFlow(0)

/**
 * Everything the app asks of the treadmill. [com.precor.treadmill.ble.BleTreadmillApi] is the one
 * implementation: belt and program control go to the board over Bluetooth, and profiles, history
 * and workouts live on the tablet.
 */
interface TreadmillApi {

    /** Moves whenever profiles, history or workouts change, or someone else becomes active. */
    val revision: StateFlow<Int> get() = UNCHANGING

    /** Moves when someone else steps up, before [revision] does. */
    val walker: StateFlow<Int> get() = UNCHANGING

    // --- Status & Control ---

    suspend fun getStatus(): StatusMessage

    suspend fun setSpeed(request: SpeedRequest): StatusMessage

    suspend fun setIncline(request: InclineRequest): StatusMessage

    suspend fun setEmulate(request: EmulateRequest): StatusMessage

    suspend fun setProxy(request: ProxyRequest): StatusMessage

    suspend fun reset(): GenericOkResponse

    // --- Programs ---

    suspend fun getProgram(): ProgramMessage

    suspend fun loadProgram(program: Program): ProgramMessage

    suspend fun startProgram(): ProgramMessage

    suspend fun startProgramWithBody(program: Program): ProgramMessage

    suspend fun quickStart(request: QuickStartRequest): GenericOkResponse

    suspend fun adjustDuration(request: AdjustDurationRequest): ProgramMessage

    suspend fun stopProgram(): ProgramMessage

    suspend fun pauseProgram(action: String? = null): ProgramMessage

    suspend fun skipInterval(): ProgramMessage

    suspend fun prevInterval(): ProgramMessage

    suspend fun extendInterval(request: ExtendRequest): ProgramMessage

    // --- History ---

    suspend fun getHistory(): List<HistoryEntry>

    suspend fun loadFromHistory(id: String): LoadHistoryResponse

    suspend fun resumeFromHistory(id: String): ProgramMessage

    // --- Workouts ---

    suspend fun getWorkouts(): List<SavedWorkout>

    suspend fun saveWorkout(request: SaveWorkoutRequest): SaveWorkoutResponse

    suspend fun renameWorkout(id: String, request: RenameWorkoutRequest): GenericOkResponse

    suspend fun deleteWorkout(id: String): GenericOkResponse

    suspend fun loadWorkout(id: String): LoadHistoryResponse

    // --- GPX ---

    suspend fun uploadGpx(file: MultipartBody.Part): GpxUploadResponse

    // --- Heart Rate Monitor ---

    suspend fun selectHrmDevice(request: HrmSelectRequest): GenericOkResponse

    suspend fun forgetHrmDevice(): GenericOkResponse

    suspend fun scanHrmDevices(): GenericOkResponse

    // --- User Profile ---

    suspend fun getUser(): UserProfile

    suspend fun updateUser(request: UpdateUserRequest): UserProfile

    // --- Profiles ---

    suspend fun getProfiles(): List<Profile>

    suspend fun createProfile(request: CreateProfileRequest): Profile

    suspend fun selectProfile(request: SelectProfileRequest): GenericOkResponse

    suspend fun getActiveProfile(): ActiveProfileResponse

    suspend fun startGuest(): GenericOkResponse

    /**
     * After a stop, waits until the workout is over and its run is stored. False if it is still
     * going when the time is up.
     */
    suspend fun awaitSessionEnd(timeoutMs: Long = 5_000): Boolean

    suspend fun updateProfile(id: String, request: UpdateProfileRequest): Profile

    suspend fun deleteProfile(id: String): GenericOkResponse

    suspend fun convertGuest(request: ConvertGuestRequest): Profile

    suspend fun uploadAvatar(id: String, file: MultipartBody.Part): GenericOkResponse

    suspend fun deleteAvatar(id: String): GenericOkResponse

    // --- Log ---

    suspend fun getLog(lines: Int = 200): LogResponse
}
