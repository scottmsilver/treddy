package com.precor.treadmill.data.remote

import com.precor.treadmill.data.preferences.isValidApiKeyFormat
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.add
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import kotlinx.serialization.json.putJsonObject
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException
import java.util.Locale
import kotlin.math.roundToInt

data class GeminiFunctionCall(
    val name: String,
    val args: Map<String, JsonElement>,
)

data class GeminiCandidateResult(
    val textParts: List<String>,
    val functionCalls: List<GeminiFunctionCall>,
    val rawContent: JsonObject?,
)

/**
 * Direct OkHttp client for Google Gemini REST API (`generateContent`).
 *
 * Used when the connected treadmill server (Esp32Tap) has offboarded AI coaching
 * to the Android companion app. The API key is sent strictly via the
 * `x-goog-api-key` HTTP header (never in query parameters, never logged).
 */
class GeminiDirectClient(
    private val okHttpClient: OkHttpClient,
    private val json: Json,
    private val baseUrl: String = DEFAULT_BASE_URL,
) {
    companion object {
        const val DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
        private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()
        private const val MAX_INTERVALS = 24
        private const val MAX_PROGRAM_NAME = 40
        private const val MAX_INTERVAL_NAME = 16

        private val INTENT_NAME_MAP = mapOf(
            "pause" to "pause_program",
            "resume" to "resume_program",
        )

        val PROGRAM_GENERATION_SYSTEM_PROMPT = """
            Design a concise treadmill interval workout JSON matching the schema.
            CRITICAL: every interval duration MUST be in whole SECONDS (e.g. 180 for 3 min, 300 for 5 min).
            The SUM of all interval durations (INCLUDING warm-up and cool-down) MUST equal the user's requested total duration in seconds — never add warm-up or cool-down on top of the requested duration.
            Use 5-9 intervals (at most $MAX_INTERVALS, start with Warm-up, end with Cool-down).
            Speed 0.5-12.0 mph (walk 2.0-4.0, jog 4.0-6.0, run 6.0-12.0). Incline 0.0-15.0 in 0.5 steps. Interval name <= $MAX_INTERVAL_NAME chars.
            Emit valid JSON only — no prose or code fences.
        """.trimIndent()

        internal val PROGRAM_RESPONSE_SCHEMA: JsonObject = buildJsonObject {
            put("type", "OBJECT")
            putJsonObject("properties") {
                putJsonObject("name") { put("type", "STRING") }
                putJsonObject("intervals") {
                    put("type", "ARRAY")
                    putJsonObject("items") {
                        put("type", "OBJECT")
                        putJsonObject("properties") {
                            putJsonObject("name") { put("type", "STRING") }
                            putJsonObject("duration") {
                                put("type", "INTEGER")
                                put("description", "Duration in whole SECONDS (e.g. 180 for 3 min)")
                            }
                            putJsonObject("speed") { put("type", "NUMBER") }
                            putJsonObject("incline") { put("type", "NUMBER") }
                        }
                        putJsonArray("required") {
                            add("name")
                            add("duration")
                            add("speed")
                            add("incline")
                        }
                    }
                }
            }
            putJsonArray("required") {
                add("name")
                add("intervals")
            }
        }

        private val EXTRACT_INTENT_SYSTEM_PROMPT =
            "You extract structured treadmill function calls from text. Return valid JSON only."

        /**
         * Builds minimal/disabled `thinkingConfig` for low-latency structured JSON calls
         * (`generateWorkout`, `extractIntent`) so Gemini 2.5/3/4 models return JSON immediately
         * instead of burning 5–8 s of hidden thinking tokens.
         */
        internal fun buildThinkingConfig(model: String): JsonObject? {
            val normalized = model.trim().removePrefix("models/").lowercase(Locale.ROOT)
            return when {
                normalized.startsWith("gemini-2.5-pro") -> buildJsonObject {
                    put("thinkingBudget", 128)
                }
                normalized.startsWith("gemini-2.5-") -> buildJsonObject {
                    put("thinkingBudget", 0)
                }
                normalized.startsWith("gemini-3") && normalized.contains("flash") -> buildJsonObject {
                    put("thinkingLevel", "minimal")
                }
                else -> null
            }
        }
    }

    suspend fun generateContent(
        apiKey: String,
        model: String,
        systemInstruction: String,
        contents: JsonArray,
        tools: JsonArray? = null,
        temperature: Double = 0.7,
        maxOutputTokens: Int = 1024,
        responseMimeType: String? = null,
        responseSchema: JsonObject? = null,
        disableThinking: Boolean = false,
    ): GeminiCandidateResult = withContext(Dispatchers.IO) {
        val key = apiKey.trim()
        if (key.isEmpty()) throw IllegalArgumentException("Missing AI coach API key")
        if (!isValidApiKeyFormat(key)) throw IllegalArgumentException("Invalid API key format")
        if (key.startsWith("auth_tokens/")) {
            throw IllegalArgumentException("Live session token is not valid for direct coach requests")
        }

        val requestPayload = buildJsonObject {
            putJsonObject("system_instruction") {
                putJsonArray("parts") {
                    addJsonObject { put("text", systemInstruction) }
                }
            }
            put("contents", contents)
            if (tools != null && tools.isNotEmpty()) {
                put("tools", tools)
            }
            putJsonObject("generationConfig") {
                put("temperature", temperature)
                put("maxOutputTokens", maxOutputTokens)
                if (!responseMimeType.isNullOrBlank()) {
                    put("responseMimeType", responseMimeType)
                }
                if (responseSchema != null) {
                    put("responseSchema", responseSchema)
                }
                if (disableThinking) {
                    buildThinkingConfig(model)?.let { put("thinkingConfig", it) }
                }
            }
        }

        val url = "${baseUrl.trimEnd('/')}/v1beta/models/$model:generateContent"
        val request = Request.Builder()
            .url(url)
            .header("x-goog-api-key", key)
            .post(requestPayload.toString().toRequestBody(JSON_MEDIA_TYPE))
            .build()

        val responseBody = okHttpClient.newCall(request).execute().use { response ->
            val bodyStr = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw IOException("AI coach request failed (HTTP ${response.code})")
            }
            bodyStr
        }

        parseCandidateResult(responseBody)
    }

    suspend fun generateWorkout(
        apiKey: String,
        model: String,
        description: String,
    ): Program {
        val contents = buildJsonArray {
            addJsonObject {
                put("role", "user")
                putJsonArray("parts") {
                    addJsonObject { put("text", description) }
                }
            }
        }
        val candidate = generateContent(
            apiKey = apiKey,
            model = model,
            systemInstruction = PROGRAM_GENERATION_SYSTEM_PROMPT,
            contents = contents,
            temperature = 0.3,
            maxOutputTokens = 1024,
            responseMimeType = "application/json",
            responseSchema = PROGRAM_RESPONSE_SCHEMA,
            disableThinking = true,
        )
        val rawText = candidate.textParts.joinToString("").trim()
        if (rawText.isEmpty()) throw IOException("Empty workout response from AI coach")
        return parseAndClampProgram(rawText)
    }

    suspend fun extractIntent(
        apiKey: String,
        model: String,
        narration: String,
        alreadyExecuted: List<String> = emptyList(),
    ): List<GeminiFunctionCall> {
        val excluded = alreadyExecuted.toSet()
        val excludeClause = if (excluded.isNotEmpty()) {
            "\n\nThese functions were ALREADY executed — exclude them: ${excluded.joinToString(", ")}"
        } else {
            ""
        }
        val prompt = """
            A voice assistant intended to control a treadmill but narrated its intent as text instead of making function calls.
            Extract the intended function calls from the text below.
            Available functions:
            - set_speed(mph: number 0-12)
            - set_incline(incline: number 0-15 in 0.5 steps)
            - generate_workout(description: string)
            - start_workout(description?: string)
            - stop_treadmill(reset?: boolean)
            - pause_program()
            - resume_program()
            - skip_interval()
            - extend_interval(seconds: number)
            - get_workout()
            - close_mic()
            Return a JSON array of objects with "name" and "args" fields. Return [] if no functions are intended.$excludeClause

            Text: "$narration"
        """.trimIndent()

        val contents = buildJsonArray {
            addJsonObject {
                put("role", "user")
                putJsonArray("parts") {
                    addJsonObject { put("text", prompt) }
                }
            }
        }
        val candidate = try {
            generateContent(
                apiKey = apiKey,
                model = model,
                systemInstruction = EXTRACT_INTENT_SYSTEM_PROMPT,
                contents = contents,
                temperature = 0.0,
                maxOutputTokens = 512,
                responseMimeType = "application/json",
                disableThinking = true,
            )
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            return emptyList()
        }

        val cleaned = stripMarkdownFences(candidate.textParts.joinToString(" ").trim())
        if (cleaned.isEmpty()) return emptyList()

        val root = runCatching { json.parseToJsonElement(cleaned) }.getOrNull() ?: return emptyList()
        val items = when (root) {
            is JsonArray -> root
            is JsonObject -> root["actions"] as? JsonArray ?: JsonArray(listOf(root))
            else -> return emptyList()
        }

        return items.mapNotNull { el ->
            val obj = el as? JsonObject ?: return@mapNotNull null
            val rawName = obj["name"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
            if (rawName.isEmpty()) return@mapNotNull null
            val mappedName = INTENT_NAME_MAP[rawName] ?: rawName
            if (mappedName in excluded) return@mapNotNull null
            val args = (obj["args"] as? JsonObject)?.entries?.associate { (k, v) -> k to v } ?: emptyMap()
            GeminiFunctionCall(name = mappedName, args = args)
        }
    }

    private fun parseCandidateResult(responseBody: String): GeminiCandidateResult {
        val root = json.parseToJsonElement(responseBody).jsonObject
        val candidates = root["candidates"]?.jsonArray
        val firstCandidate = candidates?.firstOrNull()?.jsonObject
        val content = firstCandidate?.get("content")?.jsonObject
        val parts = content?.get("parts")?.jsonArray ?: return GeminiCandidateResult(emptyList(), emptyList(), content)

        val textParts = mutableListOf<String>()
        val calls = mutableListOf<GeminiFunctionCall>()
        for (part in parts) {
            val obj = part as? JsonObject ?: continue
            obj["text"]?.jsonPrimitive?.contentOrNull?.let { t ->
                if (t.isNotBlank()) textParts += t
            }
            val fc = (obj["functionCall"] ?: obj["function_call"]) as? JsonObject
            if (fc != null) {
                val name = fc["name"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
                if (name.isNotEmpty()) {
                    val args = (fc["args"] as? JsonObject)?.entries?.associate { (k, v) -> k to v } ?: emptyMap()
                    calls += GeminiFunctionCall(name = name, args = args)
                }
            }
        }
        return GeminiCandidateResult(textParts = textParts, functionCalls = calls, rawContent = content)
    }

    internal fun parseAndClampProgram(rawText: String): Program {
        val stripped = stripMarkdownFences(rawText)
        val obj = parseJsonObjectWithSalvage(stripped)
        val rawIntervals = obj["intervals"]?.jsonArray
            ?: throw IOException("Generated workout missing intervals")
        if (rawIntervals.isEmpty()) throw IOException("Generated workout has no intervals")

        val clampedIntervals = rawIntervals.take(MAX_INTERVALS).mapIndexed { index, el ->
            val iv = el.jsonObject
            val name = iv["name"]?.jsonPrimitive?.contentOrNull?.trim()
                .orEmpty()
                .ifEmpty { "Interval ${index + 1}" }
                .take(MAX_INTERVAL_NAME)
            val rawDuration = iv["duration"]?.jsonPrimitive?.doubleOrNull ?: 60.0
            val duration = rawDuration.roundToInt().coerceIn(10, 7200).toDouble()
            val rawSpeed = iv["speed"]?.jsonPrimitive?.doubleOrNull ?: 3.0
            // Both ESP32 (program_core) and Pi (program_engine) enforce >= 0.5 mph on intervals.
            val speed = ((rawSpeed.coerceIn(0.5, 12.0) * 10.0).roundToInt() / 10.0)
            val rawIncline = iv["incline"]?.jsonPrimitive?.doubleOrNull ?: 0.0
            val incline = ((rawIncline.coerceIn(0.0, 15.0) * 2.0).roundToInt() / 2.0)
            Interval(name = name, duration = duration, speed = speed, incline = incline)
        }

        val name = obj["name"]?.jsonPrimitive?.contentOrNull?.trim()
            .orEmpty()
            .ifEmpty { "Custom Workout" }
            .take(MAX_PROGRAM_NAME)

        return Program(name = name, intervals = clampedIntervals)
    }

    private fun parseJsonObjectWithSalvage(text: String): JsonObject {
        runCatching { return json.parseToJsonElement(text).jsonObject }
        val trimmed = text.trimEnd()
        val lastBrace = trimmed.lastIndexOf('}')
        if (lastBrace > 0) {
            val salvaged = trimmed.substring(0, lastBrace + 1) + "]}"
            runCatching { return json.parseToJsonElement(salvaged).jsonObject }
        }
        throw IOException("Malformed workout response from AI coach")
    }

    private fun stripMarkdownFences(text: String): String {
        val trimmed = text.trim()
        if (!trimmed.startsWith("```")) return trimmed
        val firstNewline = trimmed.indexOf('\n')
        val withoutOpen = if (firstNewline >= 0) trimmed.substring(firstNewline + 1) else trimmed.removePrefix("```")
        return withoutOpen.removeSuffix("```").trim()
    }
}
