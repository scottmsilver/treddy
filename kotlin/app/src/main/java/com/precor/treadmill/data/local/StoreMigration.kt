package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.HistoryEntry
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.data.remote.models.RunRecord
import com.precor.treadmill.data.remote.models.SavedWorkout
import java.io.File
import java.io.IOException
import java.time.Duration
import java.time.Instant
import java.util.UUID
import kotlinx.serialization.Serializable

/** The v2 store worked out from the v1 files, not yet on disk. */
internal data class MigrationPlan(
    val device: DeviceDoc,
    val profiles: List<ProfileData>,
    /** New profile id to its v1 picture. */
    val avatars: Map<String, File>,
)

/**
 * Turns the v1 store (one set of files shared by everyone on the tablet) into one directory per
 * person. `device.json` is written last and is the commit point: until it exists the v1 files are
 * untouched and the next start does it all again.
 */
internal class StoreMigration(
    filesDir: File,
    private val files: StoreFiles,
    private val now: () -> Instant = Instant::now,
    private val newUuid: () -> String = { UUID.randomUUID().toString() },
) {
    companion object {
        private const val PROFILES = "profiles.json"
        private const val HISTORY = "history.json"
        private const val WORKOUTS = "workouts.json"
        private const val AVATARS = "avatars"
        private val V1_DOCS = listOf(PROFILES, HISTORY, WORKOUTS)
        private const val FIRST_PROFILE_ID = "1"
        private val BACKUP_KEPT_FOR: Duration = Duration.ofDays(30)
    }

    @Serializable
    private data class V1Workouts(val workouts: List<SavedWorkout> = emptyList())

    @Serializable
    private data class V1History(
        val history: List<HistoryEntry> = emptyList(),
        val runs: List<RunRecord> = emptyList(),
        val activeHistoryId: String? = null,
        val activeWalkedSec: Double = 0.0,
    )

    @Serializable
    private data class V1Profiles(
        val profiles: List<Profile> = emptyList(),
        val activeProfileId: String = FIRST_PROFILE_ID,
        val guestMode: Boolean = false,
    )

    private val paths = StorePaths(filesDir)
    private val v1Docs = V1_DOCS.map { File(paths.root, it) }
    private val replaced = File(paths.root, "profiles.replaced")
    private val v1Avatars = File(paths.root, AVATARS)

    /** Null when the store is already v2. */
    fun plan(): MigrationPlan? {
        val havePeople = paths.profiles.list().orEmpty().isNotEmpty()
        when (val d = files.read<DeviceDoc>(paths.device)) {
            // Damaged, but only a finished migration ever wrote one.
            is ReadResult.Ok -> if (havePeople || d.value.storeVersion >= STORE_VERSION) return null
            ReadResult.Corrupt -> if (havePeople) return null
            ReadResult.Missing -> if (havePeople && v1Docs.none { it.exists() }) return null
        }

        var damaged = false
        fun <T> ReadResult<T>.orDefault(default: T): T = when (this) {
            is ReadResult.Ok -> value
            ReadResult.Missing -> default
            ReadResult.Corrupt -> default.also { damaged = true }
        }
        val v1People = files.read<V1Profiles>(File(paths.root, PROFILES)).orDefault(V1Profiles())
        val v1History = files.read<V1History>(File(paths.root, HISTORY)).orDefault(V1History())
        val v1Workouts = files.read<V1Workouts>(File(paths.root, WORKOUTS)).orDefault(V1Workouts())

        val hasData = v1History.runs.isNotEmpty() || v1History.history.isNotEmpty() || v1Workouts.workouts.isNotEmpty()
        val people = v1People.profiles.distinctBy { it.id }.ifEmpty {
            // The old app showed this profile when none was saved, so the data is under that name.
            if (hasData) listOf(Profile(id = FIRST_PROFILE_ID, name = "Scott", initials = "S")) else emptyList()
        }
        val newIds = people.associate { it.id to if (StoreIds.isUuid(it.id)) it.id else newUuid() }
        val active = newIds[v1People.activeProfileId] ?: newIds.values.firstOrNull()
        val owner = newIds[FIRST_PROFILE_ID] ?: active

        val historyIds = v1History.history.associate { h ->
            h.id to (h.program?.let { StoreIds.historyId(owner.orEmpty(), it) } ?: h.id)
        }
        val runs = v1History.runs.map { if (it.id.isBlank()) it.copy(id = newUuid()) else it }
        val history = v1History.history.map { it.copy(id = historyIds.getValue(it.id)) }.distinctBy { it.id }

        val device = DeviceDoc(
            installId = newUuid(),
            runToken = newUuid(),
            storeVersion = STORE_VERSION,
            activeProfileId = active,
            guestMode = v1People.guestMode,
            activeHistoryId = v1History.activeHistoryId?.let(historyIds::get),
            activeWalkedSec = v1History.activeWalkedSec,
            migratedAt = now().toString(),
            migratedToProfileId = owner,
            keepBackup = damaged,
        )
        val profiles = people.map { p ->
            val id = newIds.getValue(p.id)
            val owns = id == owner
            ProfileData(
                profile = p.copy(id = id),
                workouts = v1Workouts.workouts.map { it.copy(id = newUuid()) },
                history = if (owns) history else emptyList(),
                runs = if (owns) runs else emptyList(),
            )
        }
        val avatars = newIds.entries
            .filter { (old, _) -> File(old).name == old } // never a path out of the folder
            .associate { (old, new) -> new to File(v1Avatars, "$old.jpg") }
            .filterValues { it.isFile }
        return MigrationPlan(device, profiles, avatars)
    }

    /** Writes [plan]. Throws [IOException] with the v1 files intact if it can't; safe to repeat. */
    fun commit(plan: MigrationPlan) {
        backUp()
        // Almost certainly a half-written earlier attempt. If device.json was lost instead, these
        // are people's runs, so the first set found is moved aside, not deleted.
        if (paths.profiles.exists() && !(!replaced.exists() && paths.profiles.renameTo(replaced)) &&
            !paths.profiles.deleteRecursively()
        ) throw IOException("Can't clear ${paths.profiles}")
        for (p in plan.profiles) {
            val profile = p.profile ?: continue
            files.write(paths.workouts(profile.id), WorkoutsDoc(p.workouts))
            files.write(paths.history(profile.id), HistoryDoc(p.history))
            files.write(paths.runs(profile.id), RunsDoc(p.runs))
            plan.avatars[profile.id]?.let { files.writeBytes(paths.avatar(profile.id), it.readBytes()) }
            files.write(paths.profile(profile.id), profile)
        }
        files.write(paths.device, plan.device)
        // Done: leftovers are retried at the next start.
        runCatching { cleanUp(plan.device) }
    }

    /** Removes v1 files that are safely in the backup, and the backup once it is old enough. */
    fun cleanUp(device: DeviceDoc) {
        for (f in v1Docs) {
            val copy = File(paths.backup, f.name)
            if (f.isFile && copy.isFile && f.readBytes().contentEquals(copy.readBytes())) f.delete()
            if (!f.exists()) File(paths.root, "${f.name}.tmp").delete()
        }
        if (v1Avatars.isDirectory && v1Docs.none { it.exists() }) v1Avatars.deleteRecursively()
        if (device.keepBackup || !paths.backup.exists()) return
        val migratedAt = runCatching { Instant.parse(device.migratedAt) }.getOrNull() ?: return
        if (Duration.between(migratedAt, now()) > BACKUP_KEPT_FOR) {
            paths.backup.deleteRecursively()
        }
    }

    private fun backUp() {
        val sources = v1Docs.filter { it.isFile } + listOf(v1Avatars).filter { it.isDirectory }
        if (paths.backup.exists() || sources.isEmpty()) return
        val partial = File(paths.backup.parentFile, "${paths.backup.name}.partial")
        partial.deleteRecursively()
        for (s in sources) {
            for (f in s.walkTopDown().filter { it.isFile }) {
                files.writeBytes(File(partial, f.relativeTo(paths.root).path), f.readBytes())
            }
        }
        if (!partial.renameTo(paths.backup)) throw IOException("Can't create ${paths.backup}")
        files.syncDir(paths.backup.parentFile)
    }
}
