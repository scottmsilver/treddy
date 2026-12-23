package com.precor.treadmill.data.sync

import com.precor.treadmill.data.local.StoreIds
import com.precor.treadmill.data.remote.models.RunRecord
import java.time.Instant
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.util.UUID
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

// The messages of docs/sync/device-api.json. What is sent has no defaults, so nothing is left
// out by accident; what is received has them all, so anything missing is tolerated.

@Serializable
data class WirePerson(@SerialName("local_id") val localId: String, val name: String)

@Serializable
data class TreadmillPairing(val kind: String, val name: String, val people: List<WirePerson>)

@Serializable
data class PhonePairing(val kind: String, @SerialName("local_id") val localId: String)

@Serializable
data class People(val people: List<WirePerson>)

/** Not a data class: its string form must never hold the key. */
@Serializable
class PairingStarted(
    val id: String = "",
    val key: String? = null,
    val code: String = "",
    val url: String = "",
    val qr: List<String> = emptyList(),
    @SerialName("expires_in") val expiresIn: Long = 600,
    @SerialName("poll_every") val pollEvery: Long = 3,
)

@Serializable
data class PairingState(val state: String = "waiting")

@Serializable
data class PersonState(
    @SerialName("local_id") val localId: String = "",
    val state: String = "member",
    val runs: Int = 0,
)

@Serializable
data class PeopleReply(
    val household: String = "",
    val treadmill: String = "",
    val people: List<PersonState> = emptyList(),
)

@Serializable
data class Run(
    val id: String,
    @SerialName("started_at") val startedAt: String?,
    @SerialName("ended_at") val endedAt: String?,
    @SerialName("utc_offset_min") val utcOffsetMin: Int,
    val elapsed: Double,
    val distance: Double,
    @SerialName("vert_feet") val vertFeet: Double,
    val calories: Double,
    @SerialName("end_reason") val endReason: String,
    @SerialName("program_name") val programName: String?,
    @SerialName("program_completed") val programCompleted: Boolean,
    @SerialName("is_manual") val isManual: Boolean,
)

@Serializable
data class Runs(@SerialName("local_id") val localId: String, val runs: List<Run>)

@Serializable
data class Refused(val id: String = "", val reason: String = "")

@Serializable
data class RunsReply(val saved: List<String> = emptyList(), val refused: List<Refused> = emptyList())

@Serializable
data class ErrorReply(val error: String? = null)

private const val MAX_TEXT = 200

/** When a stored run happened. Older files hold local times without a zone. */
internal fun instantOf(text: String?, zone: ZoneId): Instant? {
    if (text == null) return null
    return runCatching { Instant.parse(text) }
        .recoverCatching { OffsetDateTime.parse(text).toInstant() }
        .recoverCatching { LocalDateTime.parse(text).atZone(zone).toInstant() }
        .getOrNull()
}

/**
 * What leaves the tablet for one run. A UUID id stays; an older short one, which another tablet
 * may share, is made unique to this install and person. The offset is the zone's on the run's date.
 */
fun wireRun(localId: String, run: RunRecord, zone: ZoneId, installId: String): Run {
    val started = instantOf(run.startedAt, zone)
    val ended = instantOf(run.endedAt, zone)
    val id = run.id.takeIf(StoreIds::isUuid) ?: StoreIds.uuid5(
        runCatching { UUID.fromString(installId) }.getOrElse { UUID.nameUUIDFromBytes(installId.toByteArray()) },
        // A run stored without any id is told apart by what it holds.
        "$localId/" + run.id.ifEmpty { "${run.startedAt}/${run.endedAt}/${run.elapsed}/${run.distance}" },
    )
    // -1 is refused by the server with a reason; NaN and infinity can't be written as JSON at all.
    fun number(value: Double) = if (value.isFinite()) value else -1.0
    return Run(
        id = id,
        startedAt = started?.toString(),
        endedAt = ended?.toString(),
        utcOffsetMin = zone.rules.getOffset(ended ?: started ?: Instant.now()).totalSeconds / 60,
        elapsed = number(run.elapsed),
        distance = number(run.distance),
        vertFeet = number(run.vertFeet),
        calories = number(run.calories),
        endReason = run.endReason.take(MAX_TEXT),
        programName = run.programName?.take(MAX_TEXT),
        programCompleted = run.programCompleted,
        isManual = run.isManual,
    )
}
