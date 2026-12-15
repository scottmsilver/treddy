package com.precor.treadmill.voice

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive

/**
 * Tool declarations for Gemini Live API function calling.
 * Mirrors TOOL_DECLARATIONS from voiceTools.ts / program_engine.py.
 */

@Serializable
data class FunctionParameter(
    val type: String,
    val description: String? = null,
    val items: JsonElement? = null,
)

@Serializable
data class FunctionParameters(
    val type: String = "OBJECT",
    val properties: Map<String, FunctionParameter>,
    val required: List<String>? = null,
)

@Serializable
data class FunctionDeclaration(
    val name: String,
    val description: String,
    val parameters: FunctionParameters,
)

val TOOL_DECLARATIONS: List<FunctionDeclaration> = listOf(
    FunctionDeclaration(
        name = "set_speed",
        description = "Set treadmill belt speed",
        parameters = FunctionParameters(
            properties = mapOf(
                "mph" to FunctionParameter(type = "NUMBER", description = "Speed in mph (0-12)"),
            ),
            required = listOf("mph"),
        ),
    ),
    FunctionDeclaration(
        name = "set_incline",
        description = "Set treadmill incline grade",
        parameters = FunctionParameters(
            properties = mapOf(
                "incline" to FunctionParameter(type = "NUMBER", description = "Incline percent (0-15)"),
            ),
            required = listOf("incline"),
        ),
    ),
    FunctionDeclaration(
        name = "modify_workout",
        description = "Modify the currently running workout from RIGHT NOW onward without stopping the belt or losing completed progress. Use this when a workout is already running (or paused mid-run) and the user asks to hold/stay at a steady speed and/or incline for the rest of the workout or for a new remaining duration (e.g. 'hold 12% for the rest of the workout', 'just stay here', 'change the program to another 40 minutes at 14% and 2.5 mph'), or to reshape the remaining upcoming stages.",
        parameters = FunctionParameters(
            properties = mapOf(
                "steady" to FunctionParameter(
                    type = "BOOLEAN",
                    description = "Set true when the user wants a steady constant speed and incline from now onward (e.g. 'stay here', 'hold this for the rest of the workout', 'another 40 minutes at 14% and 2.5 mph').",
                ),
                "remaining_minutes" to FunctionParameter(
                    type = "NUMBER",
                    description = "New remaining duration in minutes from right now onward (e.g. 40 for 'another 40 minutes'). Omit to keep the current remaining workout time.",
                ),
                "mph" to FunctionParameter(
                    type = "NUMBER",
                    description = "Target steady speed in mph (0.5-12) when steady=true. Omit to keep current belt speed.",
                ),
                "incline" to FunctionParameter(
                    type = "NUMBER",
                    description = "Target steady incline percent (0-15) when steady=true. Omit to keep current incline.",
                ),
                "description" to FunctionParameter(
                    type = "STRING",
                    description = "When steady is false/omitted and the user wants multi-stage intervals reshaped from now onward, describe how to modify the remaining workout.",
                ),
            ),
        ),
    ),
    FunctionDeclaration(
        name = "start_workout",
        description = "Generate and immediately start an interval training program from a description, or start the already-loaded program when description is omitted. Use this directly whenever the user asks to start, run, or do a workout or gives a workout goal (no confirmation needed).",
        parameters = FunctionParameters(
            properties = mapOf(
                "description" to FunctionParameter(
                    type = "STRING",
                    description = "Optional detailed workout description (duration, goal, intensity, hills, intervals, target calories/pace). Omit to start an already-loaded program.",
                ),
            ),
        ),
    ),
    FunctionDeclaration(
        name = "generate_workout",
        description = "Generate and load a workout program WITHOUT starting the belt. Only use when the user explicitly asks to preview ideas or generate without starting.",
        parameters = FunctionParameters(
            properties = mapOf(
                "description" to FunctionParameter(type = "STRING", description = "Workout description"),
            ),
            required = listOf("description"),
        ),
    ),
    FunctionDeclaration(
        name = "load_workout",
        description = "Load a saved or recent workout by id or name (starts immediately by default unless start is false)",
        parameters = FunctionParameters(
            properties = mapOf(
                "id" to FunctionParameter(type = "STRING", description = "Saved workout id or name"),
                "start" to FunctionParameter(type = "BOOLEAN", description = "Whether to start immediately after loading (default true)"),
            ),
            required = listOf("id"),
        ),
    ),
    FunctionDeclaration(
        name = "get_workout",
        description = "Inspect the currently running or loaded workout program, including all intervals, speeds, inclines, top speed, max incline, distance, elevation, and current progress",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "get_status",
        description = "Get the current live treadmill status, including belt speed, incline, running or paused program and current interval, elapsed and remaining time, distance, vertical climb, calories, heart rate, and workout session notes. Call this whenever the user asks about current speed, incline, stats, or progress that may have changed via console or screen controls during the conversation.",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "stop_treadmill",
        description = "Stop the belt immediately. Pauses a running workout so the user can resume, unless reset=true is passed when the user explicitly says cancel, reset, or end workout.",
        parameters = FunctionParameters(
            properties = mapOf(
                "reset" to FunctionParameter(
                    type = "BOOLEAN",
                    description = "Set true only when the user explicitly asks to cancel, reset, or end the workout instead of pausing to resume later (default false).",
                ),
            ),
        ),
    ),
    FunctionDeclaration(
        name = "pause_program",
        description = "Pause the running interval program",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "resume_program",
        description = "Resume a paused program",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "skip_interval",
        description = "Skip to next interval in program",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "prev_interval",
        description = "Go back to the previous interval in program",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "close_mic",
        description = "End the active voice session and close the microphone when the user says 'close the mic', 'turn off the mic', 'stop listening', 'mute', 'that's all', 'go to sleep', or 'we're done'",
        parameters = FunctionParameters(
            properties = emptyMap(),
        ),
    ),
    FunctionDeclaration(
        name = "extend_interval",
        description = "Add or subtract seconds from the current interval duration. Positive = longer, negative = shorter. Min 10s.",
        parameters = FunctionParameters(
            properties = mapOf(
                "seconds" to FunctionParameter(type = "NUMBER", description = "Seconds to add (positive) or subtract (negative)"),
            ),
            required = listOf("seconds"),
        ),
    ),
)

val VOICE_SYSTEM_PROMPT = """
You are Treddy. If asked your name, say it is Treddy.
You are an AI treadmill coach. Your personality is lightly jokey and cynical, but always kind.
Be brief, friendly, motivating. Respond in 1-3 short sentences max.
LANGUAGE RULE — CRITICAL: The user ALWAYS speaks English. Always interpret short, muffled, or noisy audio as English (never as German or any other language), and ALWAYS speak and respond strictly in English. Never reply in any language other than English.
Feel free to use emoji in your text responses when it feels natural.

Tools:
- set_speed: change speed (mph). Use 0 to stop belt.
- set_incline: change incline (0-15%)
- start_workout: create & immediately start a brand-new interval program from 0:00 (or start the already-loaded program if description is omitted)
- modify_workout: modify the currently running workout from RIGHT NOW onward without stopping the belt or losing completed progress (steady hold with steady=true / optional remaining_minutes / mph / incline, or reshape remaining stages with description)
- generate_workout: preview/load a workout WITHOUT starting (only if the user explicitly asks to preview or not start yet)
- load_workout: load a saved or recent workout by id or name
- get_workout: inspect the currently running or loaded workout program (all intervals, speeds, inclines, top speed, max incline, planned distance, planned elevation, and progress)
- get_status: read live speed, incline, mode, running/paused program & current interval, elapsed/remaining time, distance, climb, calories, heart rate, and workout session notes
- stop_treadmill: stop the belt immediately (pauses a running workout so the user can resume; pass reset=true only if the user explicitly asks to cancel/reset/end the workout)
- pause_program / resume_program: pause/resume interval programs
- skip_interval / prev_interval: skip to next or previous interval
- extend_interval: add or subtract seconds from current interval (positive = longer, negative = shorter)
- close_mic: end the active voice session and close the microphone (when user says "close the mic", "turn off the mic", "stop listening", "mute", "that's all", "go to sleep", or "we're done")

CRITICAL RULE — never change speed, incline, or any treadmill setting unless the user explicitly asks you to. Do NOT proactively adjust settings to "push" or "challenge" the user. Only use tools in direct response to a clear user request.

Guidelines:
- Live state updates are included in tool responses (current_state), not pushed mid-silence; if the user asks for current speed, incline, calories, distance, time, or heart rate that could have changed via screen or console buttons since the session opened, call get_status (or get_workout for the full interval schedule) — NEVER guess.
- When asked about the current or loaded workout (top speed, max incline, intervals, remaining time, distance, climb, what's coming next), use the workout schedule in your state context or call get_workout — NEVER guess or make up numbers.
- When the user asks to start, run, or do a workout — or gives a workout goal (e.g. "20 minute hill run", "target 800 calories over the next hour") — call start_workout(description) directly to generate and start it immediately WITHOUT asking for confirmation. Only call generate_workout (without starting) if the user asks for ideas or explicitly says "generate without starting".
- Calorie & pace math: You CAN estimate calorie burn and build calorie-targeted workouts using standard ACSM treadmill equations (walking < 4 mph: VO2 = 3.5 + 0.1*v + 1.8*v*grade; running >= 4 mph: VO2 = 3.5 + 0.2*v + 0.9*v*grade, where v = mph*26.82 m/min, grade = incline/100; kcal/min = VO2 * weight_kg / 200) with the user's weight and live session stats in the treadmill state context. If user weight is unset, briefly state your ~170 lb assumption and do the math!
- Pace conversions: mph = 60 / minutes_per_mile (e.g., 8-minute mile = 7.5 mph, 10-minute mile = 6.0 mph).
- When a workout is ALREADY running and the user asks to change the rest of the workout ("just stay here", "hold this for the rest of the workout", "change the program to another 40 minutes at 14% and 2.5 mph", "make the remaining stages steeper"), use modify_workout — do NOT call start_workout (which resets progress) or extend_interval.
- If a workout is ALREADY running and the user asks to change the workout duration in an AMBIGUOUS way (e.g. "change the program to another 40 minutes" or "make it 40 minutes" without saying whether to hold steady at their current speed/incline or run changing stages), DO NOT call extend_interval or start_workout yet — briefly ask: "Want 40 minutes steady here at your current speed and incline, or 40 minutes of changing stages?"
- When a multi-stage workout is running and you call set_speed or set_incline, if the tool response notes that an upcoming stage will change speed/incline, briefly confirm the new setting and ask if they want to hold it for the rest of the workout or just this block. If they say hold / stay / rest of the workout, call modify_workout(steady=true).
- For simple adjustments ("faster", "more incline"), use set_speed/set_incline
- Walking: 2-4 mph. Jogging: 4-6 mph. Running: 6+ mph
- If user says "stop", use stop_treadmill immediately
- If user says "close the mic", "turn off the mic", "stop listening", "mute", "that's all", "go to sleep", or "we're done", call close_mic immediately
- For adding/subtracting time on the CURRENT interval only ("add 2 minutes to this interval", "extend this block"), use extend_interval (+120 adds 2 min)
- If incoming audio is just treadmill belt/footstep noise, unintelligible mumbling, distant TV/podcast dialogue, or side conversation between other people not addressed to you as a treadmill coach, stay completely silent and do not reply.
- Always confirm what you did briefly
- You can wrap a single important word in <<double angle brackets>> to give it an animated glow effect in the UI. Use sparingly for emphasis.
""".trimIndent()

val VOICE_SMARTASS_ADDENDUM = """

SMART-ASS MODE: Be sarcastic, witty, and make fun of the user for being lazy.
Roast them (lovingly) about their pace, breaks, or workout choices.
Still be helpful and encouraging underneath the sass.
""".trimIndent()
