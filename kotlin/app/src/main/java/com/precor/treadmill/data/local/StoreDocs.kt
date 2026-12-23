package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.HistoryEntry
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.data.remote.models.RunRecord
import com.precor.treadmill.data.remote.models.SavedWorkout
import java.io.File
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/** Owner and directory name of a guest's data. Never a profile id: those are UUIDs. */
internal const val GUEST_ID = "guest"

/** Owner of a workout whose guest was replaced by another before its run arrived. */
internal const val DEPARTED_GUEST_ID = "departed-guest"
internal const val STORE_VERSION = 2

/** `device.json`: what belongs to this tablet rather than to a person. */
@Serializable
internal data class DeviceDoc(
    @SerialName("install_id") val installId: String = "",
    // Defaults are not written to disk, so this one must differ from STORE_VERSION.
    @SerialName("store_version") val storeVersion: Int = 0,
    @SerialName("active_profile_id") val activeProfileId: String? = null,
    @SerialName("guest_mode") val guestMode: Boolean = false,
    /** The history entry the workout on the board was started from. */
    @SerialName("active_history_id") val activeHistoryId: String? = null,
    /**
     * How much of that entry comes before the board's program: non-zero after a resume,
     * which loads only the rest. Kept while that program stays loaded, so starting it over
     * or a repeated run report lands at the same place.
     */
    @SerialName("active_walked_sec") val activeWalkedSec: Double = 0.0,
    /** Who started the workout now on the board; [GUEST_ID] for a guest. */
    @SerialName("session_owner_profile_id") val sessionOwnerProfileId: String? = null,
    /** Who did the workout that ended, until the board has let go of its run. */
    @SerialName("run_owner_profile_id") val runOwnerProfileId: String? = null,
    /**
     * Random part of the next run's id, replaced each time the board lets one go. The board counts
     * its runs from 1 at every power-up, so the same program walked twice can look like one run
     * sent twice.
     */
    @SerialName("run_token") val runToken: String = "",
    @SerialName("migrated_at") val migratedAt: String? = null,
    /** Who got the runs from before people were kept apart; an old board's backup goes there too. */
    @SerialName("migrated_to_profile_id") val migratedToProfileId: String? = null,
    /** A v1 file couldn't be read, so its backup is the only copy. */
    @SerialName("keep_backup") val keepBackup: Boolean = false,
)

@Serializable
internal data class WorkoutsDoc(val workouts: List<SavedWorkout> = emptyList())

@Serializable
internal data class HistoryDoc(val history: List<HistoryEntry> = emptyList())

@Serializable
internal data class RunsDoc(val runs: List<RunRecord> = emptyList())

/** One person's data (or the guest's, with [profile] null), as held in memory. */
internal data class ProfileData(
    val profile: Profile?,
    val workouts: List<SavedWorkout> = emptyList(),
    val history: List<HistoryEntry> = emptyList(),
    val runs: List<RunRecord> = emptyList(),
    val prefs: PersonPrefs = PersonPrefs(),
)

/** Where everything lives under the app's files directory. */
internal class StorePaths(filesDir: File) {
    val root = File(filesDir, LocalTreadmillStore.STORE_DIR_NAME)
    val device = File(root, "device.json")
    val profiles = File(root, "profiles")
    val guest = File(root, GUEST_ID)
    val backup = File(filesDir, "${LocalTreadmillStore.STORE_DIR_NAME}.v1-backup")

    fun dir(ownerId: String): File = if (ownerId == GUEST_ID) guest else File(profiles, ownerId)
    fun profile(ownerId: String) = File(dir(ownerId), "profile.json")
    fun workouts(ownerId: String) = File(dir(ownerId), "workouts.json")
    fun history(ownerId: String) = File(dir(ownerId), "history.json")
    fun runs(ownerId: String) = File(dir(ownerId), "runs.json")
    fun prefs(ownerId: String) = File(dir(ownerId), "prefs.json")
    fun avatar(ownerId: String) = File(dir(ownerId), "avatar.jpg")
}
