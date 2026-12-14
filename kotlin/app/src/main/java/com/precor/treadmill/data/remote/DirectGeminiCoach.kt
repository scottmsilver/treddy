package com.precor.treadmill.data.remote

import com.precor.treadmill.data.preferences.isValidApiKeyFormat
import com.precor.treadmill.data.remote.models.ChatAction
import com.precor.treadmill.voice.VOICE_SMARTASS_ADDENDUM
import kotlinx.coroutines.CancellationException
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.add
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import kotlinx.serialization.json.putJsonObject

/**
 * On-Android direct AI text coach used when the connected treadmill server
 * has offboarded AI coaching (e.g., Esp32Tap returning HTTP 501 on `/api/chat`).
 */
class DirectGeminiCoach(
    private val geminiClient: GeminiDirectClient,
    private val toolExecutor: TreadmillToolExecutor,
    private val apiKeyProvider: suspend () -> String,
    private val chatModelProvider: suspend () -> String,
    private val smartassProvider: suspend () -> Boolean,
    private val stateContextProvider: () -> String,
    private val stopGenerationProvider: () -> Long = { 0L },
    private val workoutSessionNotes: WorkoutSessionNotes? = null,
) {
    companion object {
        private const val MAX_HISTORY_TURNS = 10
        private const val MAX_TOOL_ROUNDS = 3
        const val UNCONFIGURED_TEXT = "Add your AI Coach API key in Settings to use the coach."

        private val SYSTEM_PROMPT = """
            You are Treddy, a warm, concise AI treadmill coach.
            Reply in 1-3 short sentences max.
            CRITICAL RULE — never change speed, incline, or any treadmill setting unless the user explicitly asks you to.
            Tools:
            - set_speed(mph): change belt speed (0-12 mph; 0 stops belt)
            - set_incline(incline): change incline (0-15% in 0.5 steps)
            - generate_workout(description): design and load an interval workout without starting it
            - start_workout(description?): start the loaded workout (or generate & start a new workout from 0:00 if description is given)
            - modify_workout(steady?, remaining_minutes?, mph?, incline?, description?): modify the currently running workout from right now onward without stopping the belt or losing completed progress
            - stop_treadmill(reset?): stop belt immediately (pauses a running workout so user can resume unless reset=true to cancel/reset/end it)
            - pause_program() / resume_program(): pause or resume active program
            - skip_interval() / extend_interval(seconds): skip or adjust current interval only
            - load_workout(id, start): load a saved or recent workout by id or name
            - get_workout(): read-only inspection of the full loaded/running workout (total duration, distance, climb, top speed, max incline, and interval schedule)
            - close_mic(): end an active voice session and close the microphone
            If a workout is running and the user asks to change the workout duration ambiguously (e.g. "make it 40 minutes" without saying steady vs intervals), ask before modifying. When set_speed/set_incline notes an upcoming stage change, ask whether to hold for the rest of the workout or just this block.
            Always confirm briefly what you did.
        """.trimIndent()

        val TOOL_DECLARATIONS: JsonArray = buildJsonArray {
            addJsonObject {
                putJsonArray("functionDeclarations") {
                    add(toolDecl("set_speed", "Set treadmill belt speed in mph (0-12)", mapOf("mph" to ("NUMBER" to "Speed in mph (0-12)")), listOf("mph")))
                    add(toolDecl("set_incline", "Set treadmill incline grade in percent (0-15)", mapOf("incline" to ("NUMBER" to "Incline percent (0-15)")), listOf("incline")))
                    add(toolDecl("generate_workout", "Create and load an interval program without starting it", mapOf("description" to ("STRING" to "Workout description")), listOf("description")))
                    add(toolDecl("start_workout", "Start the loaded workout, or generate and start if description is provided", mapOf("description" to ("STRING" to "Optional workout description")), emptyList()))
                    add(
                        toolDecl(
                            "modify_workout",
                            "Modify the currently running workout from right now onward without stopping the belt or losing completed progress",
                            mapOf(
                                "steady" to ("BOOLEAN" to "True to hold a constant speed and incline from now onward"),
                                "remaining_minutes" to ("NUMBER" to "Optional new remaining duration in minutes from now onward"),
                                "mph" to ("NUMBER" to "Optional steady speed in mph (0.5-12)"),
                                "incline" to ("NUMBER" to "Optional steady incline percent (0-15)"),
                                "description" to ("STRING" to "Optional description for reshaping remaining multi-stage intervals"),
                            ),
                            emptyList(),
                        ),
                    )
                    add(
                        toolDecl(
                            "stop_treadmill",
                            "Stop the belt immediately. Pauses a running workout so the user can resume, unless reset=true is passed when the user explicitly says cancel/reset/end workout.",
                            mapOf("reset" to ("BOOLEAN" to "Set true only to cancel/reset/end the workout instead of pausing to resume")),
                            emptyList(),
                        ),
                    )
                    add(toolDecl("pause_program", "Pause the running interval program", emptyMap(), emptyList()))
                    add(toolDecl("resume_program", "Resume a paused program", emptyMap(), emptyList()))
                    add(toolDecl("skip_interval", "Skip to the next interval in the program", emptyMap(), emptyList()))
                    add(toolDecl("extend_interval", "Add or subtract seconds from the current interval", mapOf("seconds" to ("NUMBER" to "Seconds to add or subtract")), listOf("seconds")))
                    add(toolDecl("close_mic", "End the active voice session and close the microphone when the user says 'close the mic', 'stop listening', 'mute', 'that's all', 'go to sleep', or 'we're done'", emptyMap(), emptyList()))
                    add(toolDecl("get_workout", "Inspect the full loaded or running workout program (duration, planned distance/climb, top speed, max incline, and interval schedule). Read-only.", emptyMap(), emptyList()))
                    add(
                        toolDecl(
                            "load_workout",
                            "Load a saved or history workout by id or name",
                            mapOf(
                                "id" to ("STRING" to "Workout id or name"),
                                "start" to ("BOOLEAN" to "Start immediately after loading"),
                            ),
                            listOf("id"),
                        )
                    )
                }
            }
        }

        private fun toolDecl(
            name: String,
            description: String,
            properties: Map<String, Pair<String, String>>,
            required: List<String>,
        ): JsonObject = buildJsonObject {
            put("name", name)
            put("description", description)
            putJsonObject("parameters") {
                put("type", "OBJECT")
                putJsonObject("properties") {
                    for ((propName, pair) in properties) {
                        putJsonObject(propName) {
                            put("type", pair.first)
                            put("description", pair.second)
                        }
                    }
                }
                if (required.isNotEmpty()) {
                    putJsonArray("required") { required.forEach { add(it) } }
                }
            }
        }
    }

    private data class Turn(val role: String, val text: String)

    private val historyLock = Any()
    private val history = ArrayDeque<Turn>()

    fun clearHistory() = synchronized(historyLock) { history.clear() }

    suspend fun send(message: String): CoachOutcome {
        workoutSessionNotes?.recordUserNote(message)
        val apiKey = apiKeyProvider().trim()
        if (apiKey.isEmpty() || !isValidApiKeyFormat(apiKey) || apiKey.startsWith("auth_tokens/")) {
            return CoachOutcome.Unconfigured(UNCONFIGURED_TEXT)
        }
        val model = chatModelProvider().trim()
        val smartass = runCatching { smartassProvider() }.getOrDefault(false)
        val stateCtx = stateContextProvider().trim()
        // Safety fence: snapshot before outbound model round-trip so a Stop / mode drop
        // while the AI request is in flight refuses any delayed motion/start tool call.
        val startStopGen = stopGenerationProvider()
        val isStale: () -> Boolean = { stopGenerationProvider() != startStopGen }

        val systemInstruction = buildString {
            append(SYSTEM_PROMPT)
            if (smartass) append(VOICE_SMARTASS_ADDENDUM)
            if (stateCtx.isNotEmpty()) {
                append("\n\nCurrent treadmill state:\n")
                append(stateCtx)
            }
        }

        val workingContents = mutableListOf<JsonObject>()
        synchronized(historyLock) {
            for (turn in history) {
                workingContents += textTurn(turn.role, turn.text)
            }
        }
        workingContents += textTurn("user", message)

        val allActions = mutableListOf<ChatAction>()
        var finalText = ""

        try {
            repeat(MAX_TOOL_ROUNDS) {
                val candidate = geminiClient.generateContent(
                    apiKey = apiKey,
                    model = model,
                    systemInstruction = systemInstruction,
                    contents = JsonArray(workingContents),
                    tools = TOOL_DECLARATIONS,
                    disableThinking = true,
                )
                if (candidate.textParts.isNotEmpty()) {
                    finalText = candidate.textParts.joinToString(" ").trim()
                }
                if (candidate.functionCalls.isEmpty()) {
                    recordHistory(message, finalText)
                    return CoachOutcome.Reply(finalText, allActions)
                }

                // Append the model's function-call turn before sending function responses.
                candidate.rawContent?.let { workingContents += it }
                val functionResponses = mutableListOf<JsonObject>()
                for (call in candidate.functionCalls) {
                    val result = toolExecutor.execute(call.name, call.args, isStale = isStale)
                    allActions += ChatAction(name = call.name, args = call.args, result = result)
                    functionResponses += buildJsonObject {
                        putJsonObject("functionResponse") {
                            put("name", call.name)
                            putJsonObject("response") {
                                put("result", result)
                            }
                        }
                    }
                }
                workingContents += buildJsonObject {
                    put("role", "user")
                    put("parts", JsonArray(functionResponses))
                }
            }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            if (allActions.isNotEmpty()) {
                return CoachOutcome.Reply(finalText, allActions)
            }
            return CoachOutcome.Failed
        }

        recordHistory(message, finalText)
        return CoachOutcome.Reply(finalText, allActions)
    }

    private fun recordHistory(userMsg: String, modelMsg: String) {
        synchronized(historyLock) {
            history.addLast(Turn("user", userMsg))
            if (modelMsg.isNotBlank()) {
                history.addLast(Turn("model", modelMsg))
            }
            while (history.size > MAX_HISTORY_TURNS) {
                history.removeFirst()
            }
        }
    }

    private fun textTurn(role: String, text: String): JsonObject = buildJsonObject {
        put("role", role)
        putJsonArray("parts") {
            addJsonObject { put("text", text) }
        }
    }
}
