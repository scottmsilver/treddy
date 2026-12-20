package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.ChatAction

/** What a typed message to the coach ([DirectGeminiCoach]) came back with. */
sealed interface CoachOutcome {
    data class Reply(val text: String, val actions: List<ChatAction>) : CoachOutcome
    /** No AI Coach API key in Settings. */
    data class Unconfigured(val text: String) : CoachOutcome
    object Failed : CoachOutcome
}

fun CoachOutcome.toastText(): String = when (this) {
    is CoachOutcome.Reply -> text.ifBlank {
        actions.map { it.result }.filter { it.isNotBlank() }.joinToString(". ")
    }.ifBlank { "No response" }
    is CoachOutcome.Unconfigured -> text
    CoachOutcome.Failed -> "Error connecting to AI"
}
