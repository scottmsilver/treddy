package com.precor.treadmill.voice

import android.util.Log
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.models.ToolCallRequest
import com.precor.treadmill.data.remote.models.ToolCallResponse
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.serialization.json.JsonElement
import retrofit2.Call
import retrofit2.Callback
import retrofit2.Response
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/**
 * Executes Gemini Live function calls against the treadmill server.
 *
 * - On Pi (`preferDirect = false`), forwards calls to `POST /api/tool` (`server.py`'s `_exec_fn()`).
 * - On offboarded Esp32Tap (`preferDirect = true`, or when `/api/tool` responds 404/501),
 *   delegates to [directExecutor] using standard `/api/speed`, `/api/incline`, `/api/program/...` endpoints.
 */
class FunctionBridge(
    private val api: TreadmillApi,
    private val directExecutor: TreadmillToolExecutor? = null,
    private val preferDirect: Boolean = false,
    private val stopGenerationProvider: () -> Long = { 0L },
    private val awaitPromotion: (suspend () -> Boolean)? = null,
    private val authorizeAndStart: ((() -> Unit) -> Boolean) = { start ->
        start()
        true
    },
) {

    companion object {
        private const val TAG = "FunctionBridge"

        /** Voice tools that stop or hold the belt: they take the stop lane (TreadmillApi.STOP_LANE). */
        internal val STOP_TOOLS = setOf("stop_treadmill", "pause_program")

        /** Voice tools that change speed or incline: the motion lane (TreadmillApi.MOTION_LANE). */
        internal val MOTION_TOOLS = setOf("set_speed", "set_incline")

        /** Read-only inspection tools that never mutate belt or workout state. */
        internal val READ_ONLY_TOOLS = setOf("get_status", "get_workout", "get_workouts", "get_history")

        internal const val SESSION_INACTIVE_RESPONSE = "Voice session is no longer active"
    }

    data class FunctionResult(
        val name: String,
        val response: String,
        val cancelled: Boolean = false,
        val promotionAborted: Boolean = false,
    )

    private sealed interface RemoteOutcome {
        data class Done(val result: FunctionResult) : RemoteOutcome
        object FallbackToDirect : RemoteOutcome
    }

    suspend fun awaitPromotionGate(): Boolean = awaitPromotion?.invoke() ?: true

    suspend fun execute(
        name: String,
        args: Map<String, JsonElement>,
        context: String? = null,
        isCallCancelled: () -> Boolean = { false },
        originStopEpoch: Long? = null,
    ): FunctionResult {
        val startStopGen = originStopEpoch ?: stopGenerationProvider()
        if (isCallCancelled()) {
            return FunctionResult(name = name, response = "Tool call cancelled", cancelled = true)
        }
        if (awaitPromotion != null) {
            val promoted = awaitPromotion.invoke()
            if (!promoted) {
                return FunctionResult(
                    name = name,
                    response = SESSION_INACTIVE_RESPONSE,
                    promotionAborted = true,
                )
            }
            if (isCallCancelled()) {
                return FunctionResult(name = name, response = "Tool call cancelled", cancelled = true)
            }
            if (name !in STOP_TOOLS &&
                name !in READ_ONLY_TOOLS &&
                name != "pause" &&
                name != "close_mic" &&
                stopGenerationProvider() != startStopGen
            ) {
                return FunctionResult(name = name, response = TreadmillToolExecutor.STALE_STOP_REFUSAL)
            }
        }
        if ((preferDirect || name == "modify_workout" || name == "get_status") && directExecutor != null) {
            return executeDirect(name, args, directExecutor, startStopGen)
        }
        return when (val remote = executeRemote(name, args, context, startStopGen)) {
            is RemoteOutcome.Done -> remote.result
            RemoteOutcome.FallbackToDirect -> {
                val executor = directExecutor
                if (executor != null) executeDirect(name, args, executor, startStopGen)
                else FunctionResult(name = name, response = "Error executing $name: endpoint unavailable")
            }
        }
    }

    private suspend fun executeDirect(
        name: String,
        args: Map<String, JsonElement>,
        executor: TreadmillToolExecutor,
        startStopGen: Long,
    ): FunctionResult {
        var authorized = false
        authorizeAndStart { authorized = true }
        if (!authorized) {
            return FunctionResult(name = name, response = SESSION_INACTIVE_RESPONSE)
        }
        return FunctionResult(
            name = name,
            response = executor.execute(name, args) {
                name !in STOP_TOOLS && name !in READ_ONLY_TOOLS && name != "pause" && stopGenerationProvider() != startStopGen
            },
        )
    }

    private suspend fun executeRemote(
        name: String,
        args: Map<String, JsonElement>,
        context: String?,
        startStopGen: Long,
    ): RemoteOutcome = suspendCancellableCoroutine { continuation ->
        var staleRefused = false
        val started = authorizeAndStart {
            if (name !in STOP_TOOLS &&
                name !in READ_ONLY_TOOLS &&
                name != "pause" &&
                name != "close_mic" &&
                stopGenerationProvider() != startStopGen
            ) {
                staleRefused = true
                return@authorizeAndStart
            }
            val request = ToolCallRequest(name, args, context)
            val call = when (name) {
                in STOP_TOOLS -> api.execStopToolCall(request)
                in MOTION_TOOLS -> api.execMotionToolCall(request)
                else -> api.execToolCall(request)
            }
            continuation.invokeOnCancellation { call.cancel() }
            call.enqueue(object : Callback<ToolCallResponse> {
                override fun onResponse(
                    call: Call<ToolCallResponse>,
                    response: Response<ToolCallResponse>,
                ) {
                    if (!continuation.isActive) return
                    if (directExecutor != null && (response.code() == 404 || response.code() == 501)) {
                        continuation.resume(RemoteOutcome.FallbackToDirect)
                        return
                    }
                    val body = response.body()
                    val result = when {
                        !response.isSuccessful -> "Error executing $name: HTTP ${response.code()}"
                        body == null -> "Error executing $name: empty response"
                        body.ok -> body.result ?: "Done"
                        else -> "Error: ${body.error ?: "unknown"}"
                    }
                    continuation.resume(RemoteOutcome.Done(FunctionResult(name = name, response = result)))
                }

                override fun onFailure(
                    call: Call<ToolCallResponse>,
                    error: Throwable,
                ) {
                    if (!continuation.isActive) return
                    if (error is CancellationException) {
                        continuation.resumeWithException(error)
                        return
                    }
                    Log.e(TAG, "Error executing $name", error)
                    continuation.resume(
                        RemoteOutcome.Done(
                            FunctionResult(name = name, response = "Error executing $name: ${error.message}"),
                        ),
                    )
                }
            })
        }
        if (staleRefused && continuation.isActive) {
            continuation.resume(
                RemoteOutcome.Done(
                    FunctionResult(name = name, response = TreadmillToolExecutor.STALE_STOP_REFUSAL),
                ),
            )
        } else if (!started && continuation.isActive) {
            continuation.resume(
                RemoteOutcome.Done(
                    FunctionResult(name = name, response = SESSION_INACTIVE_RESPONSE),
                ),
            )
        }
    }
}
