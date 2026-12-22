package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.models.AppConfig
import kotlinx.serialization.json.JsonArray

/**
 * How [GeminiLiveClient] authenticates its WebSocket session.
 *
 * - [EPHEMERAL_TOKEN]: server-minted `auth_tokens/...` token (Pi `/api/config`),
 *   which requires `v1alpha/...BidiGenerateContentConstrained?access_token=...`.
 * - [DIRECT_API_KEY]: locally stored Android Gemini API key (Esp32Tap offboarded mode),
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
    val offboarded: Boolean,
    val tools: JsonArray? = null,
    val systemPrompt: String? = null,
    val smartassAddendum: String? = null,
)

/**
 * The voice config without a treadmill server: no credential of its own, so the key comes from
 * Settings, and Android owns the models, prompt and tools.
 */
val LOCAL_VOICE_CONFIG = AppConfig(coachOffboarded = true)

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
 * Returns true if [config] carries no single-use ephemeral token and can safely be
 * cached in memory across on-demand voice sessions (e.g. Esp32Tap offboarded / direct
 * API key mode) to eliminate the ~700 ms GET /api/config round-trip on every wake.
 *
 * Pi servers that mint single-use `ephemeral_token` / `auth_token` / `auth_tokens/...`
 * credentials return false so every connection fetches a fresh token.
 */
fun isReusableVoiceConfig(config: AppConfig?): Boolean {
    if (config == null) return false
    if (config.tokenPending == true) return false
    if (config.ephemeralToken.trim().isNotEmpty()) return false
    if (config.authToken.trim().isNotEmpty()) return false
    val apiKey = config.geminiApiKey.trim()
    if (apiKey.startsWith("auth_tokens/")) return false
    return config.coachOffboarded || apiKey.isNotEmpty()
}

/**
 * Resolve Gemini voice configuration from server `/api/config` and local Android preferences.
 *
 * Precedence:
 * 1. If the connected server returns a non-empty token/key in `/api/config` (Pi mode),
 *    the server credential wins so existing Pi deployments keep working unchanged.
 * 2. If the server returns no key/token (Esp32Tap `coach_offboarded: true`, empty fields,
 *    or `/api/config` error/501), fall back to the locally stored Android `gemini_api_key`
 *    in direct mode (`offboarded = true`).
 * 3. Returns `null` if neither source has a credential.
 */
fun resolveGeminiVoiceConfig(
    serverConfig: AppConfig?,
    localApiKey: String,
    localLiveModel: String = "",
    localChatModel: String = "",
): ResolvedGeminiVoiceConfig? {
    val serverCredential = serverConfig?.let { cfg ->
        cfg.ephemeralToken.trim()
            .ifEmpty { cfg.authToken.trim() }
            .ifEmpty { cfg.geminiApiKey.trim() }
    }.orEmpty()

    val trimmedLocalKey = localApiKey.trim()

    val (credential, authMode, offboarded) = when {
        serverCredential.isNotEmpty() -> {
            val mode = if (serverCredential.startsWith("auth_tokens/")) {
                GeminiLiveAuthMode.EPHEMERAL_TOKEN
            } else {
                GeminiLiveAuthMode.DIRECT_API_KEY
            }
            Triple(serverCredential, mode, serverConfig?.coachOffboarded == true)
        }
        trimmedLocalKey.isNotEmpty() -> {
            val mode = if (trimmedLocalKey.startsWith("auth_tokens/")) {
                GeminiLiveAuthMode.EPHEMERAL_TOKEN
            } else {
                GeminiLiveAuthMode.DIRECT_API_KEY
            }
            Triple(trimmedLocalKey, mode, true)
        }
        else -> return null
    }

    val liveModel = localLiveModel.trim()
        .ifEmpty { serverConfig?.geminiLiveModel?.trim().orEmpty() }
        .ifEmpty { serverConfig?.liveModel?.trim().orEmpty() }
        .ifEmpty { GeminiDefaults.LIVE_MODEL }

    // In offboarded mode (Esp32Tap), Android owns the AI coach model, prompt, and tools so
    // stale firmware /api/config strings (e.g. old chat model, missing close_mic, old prompt)
    // never override Android's up-to-date Arch C defaults. In Pi mode (offboarded = false),
    // server config still takes precedence for backward compatibility.
    val chatModel = if (offboarded) {
        localChatModel.trim().ifEmpty { GeminiDefaults.CHAT_MODEL }
    } else {
        localChatModel.trim()
            .ifEmpty { serverConfig?.geminiModel?.trim().orEmpty() }
            .ifEmpty { GeminiDefaults.CHAT_MODEL }
    }

    val voice = serverConfig?.geminiVoice?.trim().orEmpty()
        .ifEmpty { GeminiDefaults.VOICE }

    return ResolvedGeminiVoiceConfig(
        credential = credential,
        authMode = authMode,
        liveModel = liveModel,
        chatModel = chatModel,
        voice = voice,
        offboarded = offboarded,
        tools = if (offboarded) null else serverConfig?.tools,
        systemPrompt = if (offboarded) null else serverConfig?.systemPrompt,
        smartassAddendum = if (offboarded) null else serverConfig?.smartassAddendum,
    )
}
