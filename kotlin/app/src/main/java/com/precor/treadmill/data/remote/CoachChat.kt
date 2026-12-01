package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.ChatAction
import com.precor.treadmill.data.remote.models.ChatRequest
import com.precor.treadmill.data.remote.models.ChatResponse
import com.precor.treadmill.data.remote.models.CoachMessage
import kotlinx.coroutines.CancellationException
import kotlinx.serialization.json.Json
import retrofit2.Response

sealed interface CoachOutcome {
    /** The coach's answer: the Pi's 200 body, the ESP32's /ws coach frame, or on-Android direct Gemini. */
    data class Reply(val text: String, val actions: List<ChatAction>) : CoachOutcome
    /** ESP32 202: accepted, the answer arrives later as a coach frame. */
    data class Waiting(val text: String) : CoachOutcome
    /** ESP32 429: a previous message is still being answered. Not a connection error. */
    data class Busy(val text: String) : CoachOutcome
    /** Server offboarded coach and no local Android API key is configured. */
    data class Unconfigured(val text: String) : CoachOutcome
    object Failed : CoachOutcome
}

fun CoachOutcome.toastText(): String = when (this) {
    is CoachOutcome.Reply -> text.ifBlank {
        actions.map { it.result }.filter { it.isNotBlank() }.joinToString(". ")
    }.ifBlank { "No response" }
    is CoachOutcome.Waiting -> text
    is CoachOutcome.Busy -> text
    is CoachOutcome.Unconfigured -> text
    CoachOutcome.Failed -> "Error connecting to AI"
}

private const val PENDING_TEXT = "Thinking..."
private const val BUSY_TEXT = "Still thinking about your last message."
private const val MAX_AWAITED = 8
private const val MAX_EARLY = 4

/**
 * POST /api/chat for both servers, with automatic fallback to on-Android direct Gemini
 * when the connected treadmill server (Esp32Tap) has offboarded AI coaching (HTTP 501/404).
 *
 * The Pi answers 200 with the reply. A legacy ESP32 answers 202 naming a `turn`, then pushes
 * the reply once on /ws as a `coach` frame with that turn; a POST while one is in flight gets 429.
 * An offboarded ESP32 answers 501, at which point [directCoach] runs Gemini directly on Android.
 */
class CoachChat(
    private val api: TreadmillApi,
    private val json: Json,
    private val directCoach: (suspend (String) -> CoachOutcome)? = null,
    private val isServerOffboarded: () -> Boolean = { false },
) {
    private val lock = Any()
    private val awaited = LinkedHashSet<Long>()
    private var awaitingUnnamed = false
    private var postsInFlight = 0
    @Volatile
    private var serverMarkedOffboarded = false
    /** Frames that landed while a POST was in flight, before its 202 named the turn. */
    private val early = ArrayDeque<CoachMessage>()

    /** Call when switching servers so a Pi server isn't treated as offboarded. */
    fun resetServerMode() {
        serverMarkedOffboarded = false
    }

    suspend fun send(message: String): CoachOutcome {
        val direct = directCoach
        if (direct != null && (serverMarkedOffboarded || isServerOffboarded())) {
            return direct(message)
        }
        var shouldFallbackToDirect = false
        val outcome = run {
            synchronized(lock) { postsInFlight++ }
            try {
                val res = try {
                    api.sendChat(ChatRequest(message))
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    return@run CoachOutcome.Failed
                }
                if (direct != null && (res.code() == 501 || res.code() == 404)) {
                    shouldFallbackToDirect = true
                    return@run CoachOutcome.Failed
                }
                classify(res)
            } finally {
                synchronized(lock) { if (--postsInFlight == 0) early.clear() }
            }
        }
        if (shouldFallbackToDirect && direct != null) {
            serverMarkedOffboarded = true
            return direct(message)
        }
        return outcome
    }

    fun onFrame(frame: CoachMessage): CoachOutcome.Reply? = synchronized(lock) {
        val turn = frame.turn?.takeIf { it > 0 }
        val mine = when {
            turn != null && awaited.remove(turn) -> true
            awaitingUnnamed -> { awaitingUnnamed = false; true }
            else -> false
        }
        if (mine) return CoachOutcome.Reply(frame.text, frame.actions)
        if (postsInFlight > 0) {
            if (early.size >= MAX_EARLY) early.removeFirst()
            early.addLast(frame)
        }
        null
    }

    private fun classify(res: Response<ChatResponse>): CoachOutcome {
        if (res.code() == 429) {
            val text = res.errorBody()?.string()?.let { body ->
                runCatching { json.decodeFromString(ChatResponse.serializer(), body).text }.getOrNull()
            }
            return CoachOutcome.Busy(text?.ifBlank { null } ?: BUSY_TEXT)
        }
        if (!res.isSuccessful) return CoachOutcome.Failed
        val body = res.body() ?: ChatResponse()
        if (res.code() != 202 && body.pending != true) {
            return CoachOutcome.Reply(body.text, body.actions)
        }
        synchronized(lock) {
            val turn = body.turn?.takeIf { it > 0 }
            // An unnumbered 202 means the single pending request: the latest early frame is its answer.
            val beat = if (turn == null) early.lastOrNull() else early.firstOrNull { it.turn == turn }
            if (beat != null) {
                early.remove(beat)
                return CoachOutcome.Reply(beat.text, beat.actions)
            }
            if (turn == null) {
                awaitingUnnamed = true
            } else {
                if (awaited.size >= MAX_AWAITED) awaited.remove(awaited.first())
                awaited.add(turn)
            }
        }
        return CoachOutcome.Waiting(body.text.ifBlank { PENDING_TEXT })
    }
}
