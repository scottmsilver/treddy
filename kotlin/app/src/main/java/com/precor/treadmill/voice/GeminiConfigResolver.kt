package com.precor.treadmill.voice

/**
 * How [GeminiLiveClient] authenticates its WebSocket session, chosen by the form of the key in
 * Settings.
 *
 * - [EPHEMERAL_TOKEN]: an `auth_tokens/...` token,
 *   which requires `v1alpha/...BidiGenerateContentConstrained?access_token=...`.
 * - [DIRECT_API_KEY]: a Gemini API key,
 *   which connects directly to `v1beta/...BidiGenerateContent?key=...`.
 */
enum class GeminiLiveAuthMode {
    EPHEMERAL_TOKEN,
    DIRECT_API_KEY,
}

object GeminiDefaults {
    const val LIVE_MODEL = "gemini-3.1-flash-live-preview"
    const val CHAT_MODEL = "gemini-3-flash-preview"
    const val VOICE = "Kore"
}

data class ResolvedGeminiVoiceConfig(
    val credential: String,
    val authMode: GeminiLiveAuthMode,
    val liveModel: String,
    val chatModel: String,
    val voice: String,
)

private const val GEMINI_WS_EPHEMERAL_BASE =
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"
private const val GEMINI_WS_DIRECT_BASE =
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"

private val SECRET_QUERY_REGEX = Regex("""([?&](?:key|access_token)=)[^&\s]+""")

/**
 * Build the Gemini Live WebSocket URL for the given credential and auth mode.
 * Never log the returned URL.
 */
fun buildGeminiLiveWebSocketUrl(credential: String, authMode: GeminiLiveAuthMode): String =
    when (authMode) {
        GeminiLiveAuthMode.EPHEMERAL_TOKEN -> "$GEMINI_WS_EPHEMERAL_BASE?access_token=$credential"
        GeminiLiveAuthMode.DIRECT_API_KEY -> "$GEMINI_WS_DIRECT_BASE?key=$credential"
    }

/** Strip query secrets from exception/log messages before passing to Logcat. */
fun redactSecrets(message: String?): String {
    if (message.isNullOrEmpty()) return ""
    return SECRET_QUERY_REGEX.replace(message, "$1<redacted>")
}

/**
 * The Gemini voice configuration for the key and model overrides in Settings, or `null` when
 * there is no key.
 */
fun resolveGeminiVoiceConfig(
    localApiKey: String,
    localLiveModel: String = "",
    localChatModel: String = "",
): ResolvedGeminiVoiceConfig? {
    val credential = localApiKey.trim()
    if (credential.isEmpty()) return null
    val authMode = if (credential.startsWith("auth_tokens/")) {
        GeminiLiveAuthMode.EPHEMERAL_TOKEN
    } else {
        GeminiLiveAuthMode.DIRECT_API_KEY
    }
    return ResolvedGeminiVoiceConfig(
        credential = credential,
        authMode = authMode,
        liveModel = localLiveModel.trim().ifEmpty { GeminiDefaults.LIVE_MODEL },
        chatModel = localChatModel.trim().ifEmpty { GeminiDefaults.CHAT_MODEL },
        voice = GeminiDefaults.VOICE,
    )
}
