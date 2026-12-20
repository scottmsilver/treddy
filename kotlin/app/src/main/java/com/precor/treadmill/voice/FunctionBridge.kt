package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.TreadmillToolExecutor
import kotlinx.serialization.json.JsonElement

/** Executes Gemini Live function calls on the tablet through [executor]. */
class FunctionBridge(
    private val executor: TreadmillToolExecutor,
    private val stopGenerationProvider: () -> Long = { 0L },
    private val awaitPromotion: (suspend () -> Boolean)? = null,
    private val authorizeAndStart: ((() -> Unit) -> Boolean) = { start ->
        start()
        true
    },
) {

    companion object {
        /** Voice tools that stop or hold the belt: never refused as stale after a Stop. */
        internal val STOP_TOOLS = setOf("stop_treadmill", "pause_program")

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
        return executeDirect(name, args, startStopGen)
    }

    private suspend fun executeDirect(
        name: String,
        args: Map<String, JsonElement>,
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
}
