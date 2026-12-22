package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.*
import com.precor.treadmill.di.AppJson
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.ResponseBody.Companion.toResponseBody
import okhttp3.mockwebserver.MockResponse
import okio.Buffer
import retrofit2.HttpException
import retrofit2.Response

/** One call to the treadmill, shaped like the request a route answers. */
class TreadmillRequest(val method: String, val path: String, bodyText: String) {
    val body: Buffer = Buffer().writeUtf8(bodyText)
    val requestUrl: HttpUrl? = "http://treadmill.test$path".toHttpUrl()
}

/** Answers a [TreadmillRequest]; the tests write their treadmill as one of these. */
abstract class TreadmillRoutes {
    abstract fun dispatch(request: TreadmillRequest): MockResponse
}

/**
 * A [TreadmillApi] whose treadmill is a table of routes, for tests of the code above the API
 * ([TreadmillToolExecutor], [DirectGeminiCoach], the voice bridge). Each call becomes a
 * [TreadmillRequest] named after the endpoint it stands for; a non-2xx answer throws the same
 * [HttpException] the board's ATT errors map to.
 */
class RouteTreadmillApi : TreadmillApi {
    @Volatile
    var dispatcher: TreadmillRoutes = object : TreadmillRoutes() {
        override fun dispatch(request: TreadmillRequest) = MockResponse().setResponseCode(404)
    }

    private suspend inline fun <reified T> call(method: String, path: String, body: String = ""): T {
        val response = dispatcher.dispatch(TreadmillRequest(method, path, body))
        val code = response.status.split(' ')[1].toInt()
        val text = response.getBody()?.readUtf8().orEmpty()
        if (code !in 200..299) {
            throw HttpException(Response.error<Any>(code, text.toResponseBody("application/json".toMediaType())))
        }
        return AppJson.decodeFromString(text)
    }

    private inline fun <reified T> json(value: T): String = AppJson.encodeToString(value)

    private fun part(file: MultipartBody.Part): String = Buffer().also { file.body.writeTo(it) }.readUtf8()

    override suspend fun getStatus(): StatusMessage = call("GET", "/api/status")
    override suspend fun setSpeed(request: SpeedRequest): StatusMessage = call("POST", "/api/speed", json(request))
    override suspend fun setIncline(request: InclineRequest): StatusMessage = call("POST", "/api/incline", json(request))
    override suspend fun setEmulate(request: EmulateRequest): StatusMessage = call("POST", "/api/emulate", json(request))
    override suspend fun setProxy(request: ProxyRequest): StatusMessage = call("POST", "/api/proxy", json(request))
    override suspend fun reset(): GenericOkResponse = call("POST", "/api/reset")
    override suspend fun getProgram(): ProgramMessage = call("GET", "/api/program")
    override suspend fun loadProgram(program: Program): ProgramMessage = call("POST", "/api/program/load", json(program))
    override suspend fun startProgram(): ProgramMessage = call("POST", "/api/program/start")
    override suspend fun startProgramWithBody(program: Program): ProgramMessage = call("POST", "/api/program/start", json(program))
    override suspend fun quickStart(request: QuickStartRequest): GenericOkResponse = call("POST", "/api/program/quick-start", json(request))
    override suspend fun adjustDuration(request: AdjustDurationRequest): ProgramMessage = call("POST", "/api/program/adjust-duration", json(request))
    override suspend fun stopProgram(): ProgramMessage = call("POST", "/api/program/stop")
    override suspend fun pauseProgram(action: String?): ProgramMessage =
        call("POST", if (action == null) "/api/program/pause" else "/api/program/pause?action=$action")
    override suspend fun skipInterval(): ProgramMessage = call("POST", "/api/program/skip")
    override suspend fun prevInterval(): ProgramMessage = call("POST", "/api/program/prev")
    override suspend fun extendInterval(request: ExtendRequest): ProgramMessage = call("POST", "/api/program/extend", json(request))
    override suspend fun getHistory(): List<HistoryEntry> = call("GET", "/api/programs/history")
    override suspend fun loadFromHistory(id: String): LoadHistoryResponse = call("POST", "/api/programs/history/$id/load")
    override suspend fun resumeFromHistory(id: String): ProgramMessage = call("POST", "/api/programs/history/$id/resume")
    override suspend fun getWorkouts(): List<SavedWorkout> = call("GET", "/api/workouts")
    override suspend fun saveWorkout(request: SaveWorkoutRequest): SaveWorkoutResponse = call("POST", "/api/workouts", json(request))
    override suspend fun renameWorkout(id: String, request: RenameWorkoutRequest): GenericOkResponse = call("PUT", "/api/workouts/$id", json(request))
    override suspend fun deleteWorkout(id: String): GenericOkResponse = call("DELETE", "/api/workouts/$id")
    override suspend fun loadWorkout(id: String): LoadHistoryResponse = call("POST", "/api/workouts/$id/load")
    override suspend fun uploadGpx(file: MultipartBody.Part): GpxUploadResponse = call("POST", "/api/gpx/upload", part(file))
    override suspend fun getHrmStatus(): HrmStatusResponse = call("GET", "/api/hrm")
    override suspend fun selectHrmDevice(request: HrmSelectRequest): GenericOkResponse = call("POST", "/api/hrm/select", json(request))
    override suspend fun forgetHrmDevice(): GenericOkResponse = call("POST", "/api/hrm/forget")
    override suspend fun scanHrmDevices(): GenericOkResponse = call("POST", "/api/hrm/scan")
    override suspend fun getUser(): UserProfile = call("GET", "/api/user")
    override suspend fun updateUser(request: UpdateUserRequest): UserProfile = call("PUT", "/api/user", json(request))
    override suspend fun getProfiles(): List<Profile> = call("GET", "/api/profiles")
    override suspend fun createProfile(request: CreateProfileRequest): Profile = call("POST", "/api/profiles", json(request))
    override suspend fun selectProfile(request: SelectProfileRequest): GenericOkResponse = call("POST", "/api/profile/select", json(request))
    override suspend fun getActiveProfile(): ActiveProfileResponse = call("GET", "/api/profile/active")
    override suspend fun startGuest(): GenericOkResponse = call("POST", "/api/profile/guest")
    override suspend fun updateProfile(id: String, request: UpdateProfileRequest): Profile = call("PUT", "/api/profiles/$id", json(request))
    override suspend fun deleteProfile(id: String): GenericOkResponse = call("DELETE", "/api/profiles/$id")
    override suspend fun convertGuest(request: ConvertGuestRequest): Profile = call("POST", "/api/profile/guest/convert", json(request))
    override suspend fun uploadAvatar(id: String, file: MultipartBody.Part): GenericOkResponse = call("POST", "/api/profiles/$id/avatar", part(file))
    override suspend fun deleteAvatar(id: String): GenericOkResponse = call("DELETE", "/api/profiles/$id/avatar")
    override suspend fun getLog(lines: Int): LogResponse = call("GET", "/api/log?lines=$lines")
}
