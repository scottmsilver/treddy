package com.precor.treadmill.data.local

import com.precor.treadmill.WakeWordSensitivity
import com.precor.treadmill.data.remote.models.LenientBoolSerializer
import com.precor.treadmill.di.AppJson
import com.precor.treadmill.ui.screens.running.TrailThicknessPreset
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject

/** One person's display and voice settings, `prefs.json`. The defaults are the app's standard ones. */
@Serializable
data class PersonPrefs(
    /** Running-screen background photo key (see Backgrounds registry). */
    @SerialName("background_image") val backgroundImage: String = "ridge",
    /** Center switchback trail thickness preset key (see [TrailThicknessPreset]). */
    @SerialName("trail_thickness") val trailThickness: String = TrailThicknessPreset.DEFAULT.key,
    @Serializable(with = LenientBoolSerializer::class) @SerialName("smartass_mode") val smartassMode: Boolean = false,
    @Serializable(with = LenientBoolSerializer::class) @SerialName("voice_input_enabled") val voiceInputEnabled: Boolean = true,
    /** See [WakeWordSensitivity]. */
    @SerialName("wake_word_sensitivity") val wakeWordSensitivity: String = WakeWordSensitivity.DEFAULT.key,
    /** Wake-word-free direct commands strictly while a workout/belt is moving. */
    @Serializable(with = LenientBoolSerializer::class) @SerialName("hands_free_workout_commands")
    val handsFreeWorkoutCommands: Boolean = false,
) {
    companion object {
        /** One value that can't be read becomes its default; it mustn't take a voice opt-out with it. */
        fun from(doc: JsonObject): PersonPrefs {
            fun read(map: Map<String, JsonElement>) = AppJson.decodeFromJsonElement(serializer(), JsonObject(map))
            return read(doc.filter { (key, value) -> runCatching { read(mapOf(key to value)) }.isSuccess })
        }
    }
}
