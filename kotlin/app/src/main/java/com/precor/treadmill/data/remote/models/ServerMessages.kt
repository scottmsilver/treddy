package com.precor.treadmill.data.remote.models

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

sealed interface ServerMessage

@Serializable
data class StatusMessage(
    val type: String = "status",
    @Serializable(with = LenientBoolSerializer::class) val proxy: Boolean,
    @Serializable(with = LenientBoolSerializer::class) val emulate: Boolean,
    @Serializable(with = LenientIntSerializer::class) @SerialName("emu_speed") val emuSpeed: Int,
    @Serializable(with = LenientDoubleSerializer::class) @SerialName("emu_speed_mph") val emuSpeedMph: Double,
    @Serializable(with = LenientDoubleSerializer::class) @SerialName("emu_incline") val emuIncline: Double,
    val speed: Double? = null,
    val incline: Double? = null,
    val motor: Map<String, String> = emptyMap(),
    @Serializable(with = LenientBoolSerializer::class) @SerialName("treadmill_connected") val treadmillConnected: Boolean,
    @Serializable(with = LenientIntSerializer::class) @SerialName("heart_rate") val heartRate: Int = 0,
    @Serializable(with = LenientBoolSerializer::class) @SerialName("hrm_connected") val hrmConnected: Boolean = false,
    @SerialName("hrm_device") val hrmDevice: String = "",
) : ServerMessage

@Serializable
data class SessionMessage(
    val type: String = "session",
    @Serializable(with = LenientBoolSerializer::class) val active: Boolean,
    @Serializable(with = LenientDoubleSerializer::class) val elapsed: Double,
    @Serializable(with = LenientDoubleSerializer::class) val distance: Double,
    @Serializable(with = LenientDoubleSerializer::class) @SerialName("vert_feet") val vertFeet: Double,
    @Serializable(with = LenientDoubleSerializer::class) val calories: Double = 0.0,
    @SerialName("wall_started_at") val wallStartedAt: String,
    @SerialName("end_reason") val endReason: String? = null,
) : ServerMessage

@Serializable
data class Interval(
    val name: String,
    @Serializable(with = LenientDoubleSerializer::class) val duration: Double,
    @Serializable(with = LenientDoubleSerializer::class) val speed: Double,
    @Serializable(with = LenientDoubleSerializer::class) val incline: Double,
)

@Serializable
data class Program(
    val name: String,
    @Serializable(with = LenientNullableBoolSerializer::class) val manual: Boolean? = null,
    val intervals: List<Interval>,
)

@Serializable
data class ProgramMessage(
    val type: String = "program",
    val program: Program? = null,
    @Serializable(with = LenientBoolSerializer::class) val running: Boolean = false,
    @Serializable(with = LenientBoolSerializer::class) val paused: Boolean = false,
    @Serializable(with = LenientBoolSerializer::class) val completed: Boolean = false,
    @Serializable(with = LenientIntSerializer::class) @SerialName("current_interval") val currentInterval: Int = 0,
    @Serializable(with = LenientDoubleSerializer::class) @SerialName("interval_elapsed") val intervalElapsed: Double = 0.0,
    @Serializable(with = LenientDoubleSerializer::class) @SerialName("total_elapsed") val totalElapsed: Double = 0.0,
    @Serializable(with = LenientDoubleSerializer::class) @SerialName("total_duration") val totalDuration: Double = 0.0,
    val encouragement: String? = null,
    val error: String? = null,
) : ServerMessage

@Serializable
data class ConnectionMessage(
    val type: String = "connection",
    @Serializable(with = LenientBoolSerializer::class) val connected: Boolean,
) : ServerMessage

@Serializable
data class HRMessage(
    val type: String = "hr",
    val bpm: Int,
    @Serializable(with = LenientBoolSerializer::class) val connected: Boolean,
    val device: String = "",
    val address: String = "",
) : ServerMessage

@Serializable
data class HrmDevice(
    val address: String,
    val name: String,
    val rssi: Int = 0,
)

@Serializable
data class ScanResultMessage(
    val type: String = "scan_result",
    val devices: List<HrmDevice>,
) : ServerMessage
