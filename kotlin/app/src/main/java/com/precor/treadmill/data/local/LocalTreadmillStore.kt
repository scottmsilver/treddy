package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.*
import com.precor.treadmill.di.AppJson
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.time.Instant
import java.util.UUID
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Tablet-local atomic JSON persistence store replacing ESP32 LittleFS storage for Bucket B routes:
 * - `files/local_store/workouts.json`
 * - `files/local_store/history.json`
 * - `files/local_store/profiles.json`
 * - `files/local_store/avatars/<id>.jpg`
 *
 * Every mutation writes to `<file>.tmp` and atomically renames over `<file>`.
 * Also supports idempotent import of Board 1 `esp32tap-backup` JSON files (both binary hex
 * records from `program_core::record` and plain JSON records) and auto-imports
 * `files/board1_backup_import.json` on startup if present.
 */
class LocalTreadmillStore(
    private val filesDir: File,
    private val json: Json = AppJson,
    private val wallIsoNow: () -> String = { Instant.now().toString() },
) {
    companion object {
        const val STORE_DIR_NAME = "local_store"
        const val WORKOUTS_FILE = "workouts.json"
        const val HISTORY_FILE = "history.json"
        const val PROFILES_FILE = "profiles.json"
        const val AVATARS_DIR = "avatars"
        const val AUTO_IMPORT_FILENAME = "board1_backup_import.json"
        const val MAX_HISTORY = 50
        const val MAX_RUNS = 200
        private const val DEFAULT_PROFILE_ID = "1"

        private fun defaultProfile(): Profile = Profile(
            id = DEFAULT_PROFILE_ID,
            name = "Scott",
            color = "#d4c4a8",
            initials = "S",
            weightLbs = 154.0,
            vestLbs = 0.0,
            hasAvatar = false,
        )
    }

    @Serializable
    private data class WorkoutsDoc(
        val workouts: List<SavedWorkout> = emptyList(),
    )

    @Serializable
    private data class HistoryDoc(
        val history: List<HistoryEntry> = emptyList(),
        val runs: List<RunRecord> = emptyList(),
        /** The history entry the workout on the board was started from. */
        val activeHistoryId: String? = null,
        /**
         * How much of that entry comes before the board's program: non-zero after a resume,
         * which loads only the rest. Kept while that program stays loaded, so starting it over
         * or a repeated run report lands at the same place.
         */
        val activeWalkedSec: Double = 0.0,
    )

    @Serializable
    private data class ProfilesDoc(
        val profiles: List<Profile> = listOf(defaultProfile()),
        val activeProfileId: String = DEFAULT_PROFILE_ID,
        val guestMode: Boolean = false,
    )

    data class ImportResult(
        val workoutsImported: Int,
        val historyImported: Int,
        val runsImported: Int,
    )

    data class ResumeSlice(
        val entry: HistoryEntry,
        val walkedPrefix: List<Interval>,
        val remainingProgram: Program,
    )

    private val lock = Any()
    private val storeDir = File(filesDir, STORE_DIR_NAME)
    private val avatarsDir = File(storeDir, AVATARS_DIR)
    private val workoutsFile = File(storeDir, WORKOUTS_FILE)
    private val historyFile = File(storeDir, HISTORY_FILE)
    private val profilesFile = File(storeDir, PROFILES_FILE)

    private var workoutsDoc: WorkoutsDoc = WorkoutsDoc()
    private var historyDoc: HistoryDoc = HistoryDoc()
    private var profilesDoc: ProfilesDoc = ProfilesDoc()

    init {
        synchronized(lock) {
            storeDir.mkdirs()
            avatarsDir.mkdirs()
            workoutsDoc = readJsonOrDefault(workoutsFile) { WorkoutsDoc() }
            historyDoc = readJsonOrDefault(historyFile) { HistoryDoc() }
            profilesDoc = readJsonOrDefault(profilesFile) { ProfilesDoc() }
            if (profilesDoc.profiles.isEmpty()) {
                profilesDoc = ProfilesDoc()
                writeAtomic(profilesFile, profilesDoc)
            }
            autoImportBoardBackupIfPresentLocked()
        }
    }

    // --- Workouts ---

    fun getWorkouts(): List<SavedWorkout> = synchronized(lock) {
        workoutsDoc.workouts.map { enrichWorkout(it) }
    }

    fun getWorkoutById(id: String): SavedWorkout? = synchronized(lock) {
        workoutsDoc.workouts.firstOrNull { it.id == id }?.let { enrichWorkout(it) }
    }

    fun saveWorkout(request: SaveWorkoutRequest): SaveWorkoutResponse = synchronized(lock) {
        val fromHistory = request.historyId?.let { hid ->
            historyDoc.history.firstOrNull { it.id == hid }
        }
        val program = request.program ?: fromHistory?.program
            ?: return SaveWorkoutResponse(ok = false, error = "No program to save")
        if (program.intervals.isEmpty()) {
            return SaveWorkoutResponse(ok = false, error = "Program has no intervals")
        }

        val fp = programFingerprint(program)
        val existing = workoutsDoc.workouts.firstOrNull { w ->
            w.program != null && programFingerprint(w.program) == fp && w.name == program.name
        }
        if (existing != null) {
            return SaveWorkoutResponse(ok = true, workout = enrichWorkout(existing))
        }

        val totalDur = program.intervals.sumOf { it.duration }.roundToInt()
        val now = wallIsoNow()
        val workout = SavedWorkout(
            id = newId("w"),
            name = program.name.ifBlank { "Workout" },
            program = program,
            createdAt = now,
            source = request.source ?: if (fromHistory != null) "generated" else "manual",
            prompt = request.prompt ?: fromHistory?.prompt.orEmpty(),
            timesUsed = 0,
            lastUsed = null,
            totalDuration = totalDur,
        )
        val nextWorkoutsDoc = workoutsDoc.copy(workouts = listOf(workout) + workoutsDoc.workouts)
        writeAtomic(workoutsFile, nextWorkoutsDoc)
        workoutsDoc = nextWorkoutsDoc

        // Link matching history entry if saved from history
        if (fromHistory != null) {
            val updatedHistory = historyDoc.history.map { h ->
                if (h.id == fromHistory.id) h.copy(saved = true, savedWorkoutId = workout.id) else h
            }
            val nextHistoryDoc = historyDoc.copy(history = updatedHistory)
            writeAtomic(historyFile, nextHistoryDoc)
            historyDoc = nextHistoryDoc
        }

        SaveWorkoutResponse(ok = true, workout = enrichWorkout(workout))
    }

    fun renameWorkout(id: String, name: String): GenericOkResponse = synchronized(lock) {
        val trimmed = name.trim().take(40)
        if (trimmed.isEmpty()) return GenericOkResponse(ok = false, error = "Name cannot be empty")
        val idx = workoutsDoc.workouts.indexOfFirst { it.id == id }
        if (idx < 0) return GenericOkResponse(ok = false, error = "Workout not found")
        val updated = workoutsDoc.workouts.toMutableList()
        val cur = updated[idx]
        updated[idx] = cur.copy(
            name = trimmed,
            program = cur.program?.copy(name = trimmed),
        )
        val nextWorkoutsDoc = workoutsDoc.copy(workouts = updated)
        writeAtomic(workoutsFile, nextWorkoutsDoc)
        workoutsDoc = nextWorkoutsDoc
        GenericOkResponse(ok = true)
    }

    fun deleteWorkout(id: String): GenericOkResponse = synchronized(lock) {
        val before = workoutsDoc.workouts.size
        val remaining = workoutsDoc.workouts.filterNot { it.id == id }
        if (remaining.size == before) return GenericOkResponse(ok = false, error = "Workout not found")
        val nextWorkoutsDoc = workoutsDoc.copy(workouts = remaining)
        writeAtomic(workoutsFile, nextWorkoutsDoc)
        workoutsDoc = nextWorkoutsDoc

        // Unlink any history entries referencing this workout
        val updatedHistory = historyDoc.history.map { h ->
            if (h.savedWorkoutId == id) h.copy(saved = false, savedWorkoutId = null) else h
        }
        val nextHistoryDoc = historyDoc.copy(history = updatedHistory)
        writeAtomic(historyFile, nextHistoryDoc)
        historyDoc = nextHistoryDoc
        GenericOkResponse(ok = true)
    }

    fun markWorkoutUsed(id: String): SavedWorkout? = synchronized(lock) {
        val idx = workoutsDoc.workouts.indexOfFirst { it.id == id }
        if (idx < 0) return null
        val cur = workoutsDoc.workouts[idx]
        val updatedItem = cur.copy(
            timesUsed = cur.timesUsed + 1,
            lastUsed = wallIsoNow(),
        )
        val list = workoutsDoc.workouts.toMutableList()
        list.removeAt(idx)
        list.add(0, updatedItem)
        val next = workoutsDoc.copy(workouts = list)
        writeAtomic(workoutsFile, next)
        workoutsDoc = next
        enrichWorkout(updatedItem)
    }

    // --- History & Runs ---

    fun getHistory(): List<HistoryEntry> = synchronized(lock) {
        historyDoc.history.map { enrichHistory(it) }
    }

    fun getHistoryById(id: String): HistoryEntry? = synchronized(lock) {
        historyDoc.history.firstOrNull { it.id == id }?.let { enrichHistory(it) }
    }

    fun recordProgramLoaded(
        program: Program,
        prompt: String? = null,
    ): HistoryEntry = synchronized(lock) {
        val totalDur = program.intervals.sumOf { it.duration }
        val fp = programFingerprint(program)
        val matchedWorkout = workoutsDoc.workouts.firstOrNull { w ->
            w.program != null && programFingerprint(w.program) == fp
        }
        val existingIdx = historyDoc.history.indexOfFirst { h ->
            h.program != null && programFingerprint(h.program) == fp && h.program.name == program.name
        }
        val entry = if (existingIdx >= 0) {
            val prev = historyDoc.history[existingIdx]
            prev.copy(
                program = program,
                totalDuration = totalDur,
                saved = matchedWorkout != null,
                savedWorkoutId = matchedWorkout?.id,
            )
        } else {
            HistoryEntry(
                id = newId("h"),
                prompt = prompt,
                program = program,
                createdAt = wallIsoNow(),
                totalDuration = totalDur,
                completed = false,
                lastInterval = 0,
                lastElapsed = 0.0,
                saved = matchedWorkout != null,
                savedWorkoutId = matchedWorkout?.id,
            )
        }
        val list = historyDoc.history.toMutableList()
        if (existingIdx >= 0) list.removeAt(existingIdx)
        list.add(0, entry)
        commitActiveHistory(historyDoc.copy(history = list.take(MAX_HISTORY), activeHistoryId = entry.id, activeWalkedSec = 0.0))
        enrichHistory(entry)
    }

    /**
     * Notes that the workout now on the board was started from [historyId], with [walkedSec]
     * of it already walked (a resume sends the board only the rest).
     */
    fun markHistoryActive(historyId: String, walkedSec: Double) = synchronized(lock) {
        commitActiveHistory(historyDoc.copy(activeHistoryId = historyId, activeWalkedSec = walkedSec.coerceAtLeast(0.0)))
    }

    /**
     * Persists a history doc that makes a new entry active. If the write fails, the previous
     * entry must not stay active: the board now runs something else, so a finished run would be
     * credited to the wrong entry. The in-memory cursor is cleared and the failure rethrown.
     */
    private fun commitActiveHistory(next: HistoryDoc) {
        try {
            writeAtomic(historyFile, next)
            historyDoc = next
        } catch (e: Exception) {
            historyDoc = historyDoc.copy(activeHistoryId = null, activeWalkedSec = 0.0)
            throw e
        }
    }

    /** The board's program no longer comes from history (Quick Start replaced it). */
    fun clearHistoryActive() = synchronized(lock) {
        if (historyDoc.activeHistoryId == null) return@synchronized
        val next = historyDoc.copy(activeHistoryId = null, activeWalkedSec = 0.0)
        writeAtomic(historyFile, next)
        historyDoc = next
    }

    /**
     * Records a completed or stopped run received from board `BULK_STREAM(LastRunJson)`,
     * updating the matching history entry's resume cursor (`lastInterval`, `lastElapsed`, `completed`).
     */
    fun recordCompletedRun(
        run: RunRecord,
        program: Program? = null,
        lastInterval: Int = 0,
        lastElapsedSec: Double = run.elapsed,
    ) = synchronized(lock) {
        val runWithId = if (run.id.isBlank()) run.copy(id = newId("r")) else run
        val isDup = historyDoc.runs.any { existing ->
            existing.programName == runWithId.programName &&
                abs(existing.elapsed - runWithId.elapsed) < 1.0 &&
                abs(existing.distance - runWithId.distance) < 0.005 &&
                existing.endReason == runWithId.endReason &&
                existing.endedAt == runWithId.endedAt &&
                runWithId.endedAt != null
        }
        val nextRuns = if (isDup) historyDoc.runs else (listOf(runWithId) + historyDoc.runs).take(MAX_RUNS)

        var nextHistory = historyDoc.history.toMutableList()
        val activeIdx = startedEntryIndex(nextHistory, runWithId, program)
        if (activeIdx >= 0) {
            // The run belongs to the workout that was started, however the board's copy was
            // reshaped on the way (a resume slice, a coach change): keep that workout and move
            // its cursor by what this run walked.
            val cur = nextHistory.removeAt(activeIdx)
            val intervals = cur.program?.intervals.orEmpty()
            val totalDur = intervals.sumOf { it.duration }
            val cursor = (historyDoc.activeWalkedSec + lastElapsedSec).coerceIn(0.0, totalDur)
            nextHistory.add(
                0,
                cur.copy(
                    totalDuration = totalDur,
                    completed = runWithId.programCompleted || (totalDur > 0 && cursor >= totalDur - 1.0),
                    lastInterval = intervalIndexAt(intervals, cursor),
                    lastElapsed = cursor,
                    lastRun = runWithId,
                    lastRunText = formatRunText(runWithId),
                ),
            )
        } else if (program != null && program.intervals.isNotEmpty()) {
            val fp = programFingerprint(program)
            val idx = nextHistory.indexOfFirst { h ->
                h.program != null && programFingerprint(h.program) == fp
            }
            val totalDur = program.intervals.sumOf { it.duration }
            val completed = runWithId.programCompleted || (totalDur > 0 && lastElapsedSec >= totalDur - 1.0)
            if (idx >= 0) {
                val cur = nextHistory.removeAt(idx)
                nextHistory.add(
                    0,
                    cur.copy(
                        completed = completed,
                        lastInterval = lastInterval,
                        lastElapsed = lastElapsedSec.coerceAtLeast(0.0),
                        lastRun = runWithId,
                        lastRunText = formatRunText(runWithId),
                    ),
                )
            } else if (!runWithId.isManual) {
                val matchedWorkout = workoutsDoc.workouts.firstOrNull { w ->
                    w.program != null && programFingerprint(w.program) == fp
                }
                nextHistory.add(
                    0,
                    HistoryEntry(
                        id = newId("h"),
                        program = program,
                        createdAt = runWithId.startedAt ?: wallIsoNow(),
                        totalDuration = totalDur,
                        completed = completed,
                        lastInterval = lastInterval,
                        lastElapsed = lastElapsedSec.coerceAtLeast(0.0),
                        saved = matchedWorkout != null,
                        savedWorkoutId = matchedWorkout?.id,
                        lastRun = runWithId,
                        lastRunText = formatRunText(runWithId),
                    ),
                )
            }
        }
        val nextHistoryDoc = historyDoc.copy(history = nextHistory.take(MAX_HISTORY), runs = nextRuns)
        writeAtomic(historyFile, nextHistoryDoc)
        historyDoc = nextHistoryDoc
    }

    /**
     * Where the started workout sits in [history], or -1 when this run is not it: a manual run,
     * or a program of another name (one loaded on the board by something other than this app).
     */
    private fun startedEntryIndex(history: List<HistoryEntry>, run: RunRecord, program: Program?): Int {
        if (run.isManual) return -1
        val id = historyDoc.activeHistoryId ?: return -1
        val idx = history.indexOfFirst { it.id == id }
        if (idx < 0) return -1
        val name = program?.name ?: run.programName ?: return -1
        return if (history[idx].program?.name == name) idx else -1
    }

    private fun intervalIndexAt(intervals: List<Interval>, elapsedSec: Double): Int {
        var end = 0.0
        intervals.forEachIndexed { i, iv ->
            end += iv.duration
            if (elapsedSec < end) return i
        }
        return (intervals.size - 1).coerceAtLeast(0)
    }

    /**
     * Slices a resumable [HistoryEntry] into `(walkedPrefix, remainingProgram)` so the caller
     * can install the walked prefix in `ActiveRunTimelineState` and push `remainingProgram` to
     * the board via `ProgBegin/Chunk/Commit(Start)`.
     */
    fun buildResumeSlice(historyId: String): ResumeSlice? = synchronized(lock) {
        val entry = historyDoc.history.firstOrNull { it.id == historyId } ?: return null
        val prog = entry.program ?: return null
        if (prog.intervals.isEmpty()) return null
        val elapsed = entry.lastElapsed.coerceAtLeast(0.0)
        if (entry.completed || elapsed <= 0.0) {
            return ResumeSlice(entry = enrichHistory(entry), walkedPrefix = emptyList(), remainingProgram = prog)
        }

        val prefix = mutableListOf<Interval>()
        val remaining = mutableListOf<Interval>()
        var cursor = 0.0
        for (iv in prog.intervals) {
            val dur = iv.duration.coerceAtLeast(1.0)
            if (cursor + dur <= elapsed) {
                prefix += iv
            } else if (cursor < elapsed) {
                val done = (elapsed - cursor).roundToInt().coerceAtLeast(1)
                val left = (dur - done).roundToInt().coerceAtLeast(10)
                prefix += iv.copy(duration = done.toDouble())
                remaining += iv.copy(duration = left.toDouble())
            } else {
                remaining += iv
            }
            cursor += dur
        }
        if (remaining.isEmpty()) return null
        ResumeSlice(
            entry = enrichHistory(entry),
            walkedPrefix = prefix,
            remainingProgram = prog.copy(intervals = remaining),
        )
    }

    // --- User & Profiles ---

    fun getUser(): UserProfile = synchronized(lock) {
        val active = activeProfileLocked()
        UserProfile(
            id = active?.id ?: DEFAULT_PROFILE_ID,
            weightLbs = (active?.weightLbs ?: 154.0).roundToInt(),
            vestLbs = (active?.vestLbs ?: 0.0).roundToInt(),
        )
    }

    fun updateUser(req: UpdateUserRequest): UserProfile = synchronized(lock) {
        val active = activeProfileLocked() ?: profilesDoc.profiles.first()
        val updated = active.copy(
            weightLbs = req.weightLbs?.toDouble() ?: active.weightLbs,
            vestLbs = req.vestLbs?.toDouble() ?: active.vestLbs,
        )
        val nextList = profilesDoc.profiles.map { if (it.id == updated.id) updated else it }
        val nextProfilesDoc = profilesDoc.copy(profiles = nextList)
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        UserProfile(
            id = updated.id,
            weightLbs = updated.weightLbs.roundToInt(),
            vestLbs = updated.vestLbs.roundToInt(),
        )
    }

    fun getProfiles(): List<Profile> = synchronized(lock) { profilesDoc.profiles }

    fun getActiveProfile(): ActiveProfileResponse = synchronized(lock) {
        if (profilesDoc.guestMode) {
            ActiveProfileResponse(profile = null, guestMode = true)
        } else {
            ActiveProfileResponse(profile = activeProfileLocked(), guestMode = false)
        }
    }

    fun createProfile(req: CreateProfileRequest): Profile = synchronized(lock) {
        val name = req.name.trim().ifEmpty { "Runner" }.take(32)
        val initials = req.initials?.trim()?.take(2)?.ifEmpty { null }
            ?: name.split(" ").filter { it.isNotBlank() }.take(2).joinToString("") { it.first().uppercase() }
                .ifEmpty { "?" }
        val profile = Profile(
            id = newId("p"),
            name = name,
            color = req.color?.ifBlank { null } ?: "#d4c4a8",
            initials = initials,
            weightLbs = req.weightLbs ?: 154.0,
            vestLbs = 0.0,
            hasAvatar = false,
        )
        val nextProfilesDoc = profilesDoc.copy(profiles = profilesDoc.profiles + profile)
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        profile
    }

    fun selectProfile(id: String): GenericOkResponse = synchronized(lock) {
        if (profilesDoc.profiles.none { it.id == id }) {
            return GenericOkResponse(ok = false, error = "Profile not found")
        }
        val nextProfilesDoc = profilesDoc.copy(activeProfileId = id, guestMode = false)
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        GenericOkResponse(ok = true)
    }

    fun startGuest(): GenericOkResponse = synchronized(lock) {
        val nextProfilesDoc = profilesDoc.copy(guestMode = true)
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        GenericOkResponse(ok = true)
    }

    fun updateProfile(id: String, req: UpdateProfileRequest): Profile = synchronized(lock) {
        val cur = profilesDoc.profiles.firstOrNull { it.id == id }
            ?: throw IllegalArgumentException("Profile not found: $id")
        val nextName = req.name?.trim()?.take(32)?.ifEmpty { cur.name } ?: cur.name
        val updated = cur.copy(
            name = nextName,
            color = req.color ?: cur.color,
            weightLbs = req.weightLbs?.toDouble() ?: cur.weightLbs,
            vestLbs = req.vestLbs?.toDouble() ?: cur.vestLbs,
        )
        val nextProfilesDoc = profilesDoc.copy(profiles = profilesDoc.profiles.map { if (it.id == id) updated else it })
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        updated
    }

    fun deleteProfile(id: String): GenericOkResponse = synchronized(lock) {
        if (profilesDoc.profiles.size <= 1) {
            return GenericOkResponse(ok = false, error = "Cannot delete the last profile")
        }
        val remaining = profilesDoc.profiles.filterNot { it.id == id }
        if (remaining.size == profilesDoc.profiles.size) {
            return GenericOkResponse(ok = false, error = "Profile not found")
        }
        avatarFile(id).delete()
        val nextActive = if (profilesDoc.activeProfileId == id) remaining.first().id else profilesDoc.activeProfileId
        val nextProfilesDoc = profilesDoc.copy(profiles = remaining, activeProfileId = nextActive)
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        GenericOkResponse(ok = true)
    }

    fun convertGuest(req: ConvertGuestRequest): Profile = synchronized(lock) {
        val created = createProfile(
            CreateProfileRequest(
                name = req.name,
                color = req.color,
                initials = req.initials,
                weightLbs = req.weightLbs,
            ),
        )
        val nextProfilesDoc = profilesDoc.copy(activeProfileId = created.id, guestMode = false)
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        created
    }

    fun saveAvatar(id: String, bytes: ByteArray): GenericOkResponse = synchronized(lock) {
        val cur = profilesDoc.profiles.firstOrNull { it.id == id }
            ?: return GenericOkResponse(ok = false, error = "Profile not found")
        avatarsDir.mkdirs()
        val target = avatarFile(id)
        val tmp = File(avatarsDir, "$id.jpg.tmp")
        tmp.writeBytes(bytes)
        if (!tmp.renameTo(target)) {
            tmp.copyTo(target, overwrite = true)
            tmp.delete()
        }
        val nextProfilesDoc = profilesDoc.copy(
            profiles = profilesDoc.profiles.map { if (it.id == id) cur.copy(hasAvatar = true, avatarVersion = System.currentTimeMillis()) else it },
        )
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        GenericOkResponse(ok = true)
    }

    fun deleteAvatar(id: String): GenericOkResponse = synchronized(lock) {
        val cur = profilesDoc.profiles.firstOrNull { it.id == id }
            ?: return GenericOkResponse(ok = false, error = "Profile not found")
        avatarFile(id).delete()
        val nextProfilesDoc = profilesDoc.copy(
            profiles = profilesDoc.profiles.map { if (it.id == id) cur.copy(hasAvatar = false, avatarVersion = System.currentTimeMillis()) else it },
        )
        writeAtomic(profilesFile, nextProfilesDoc)
        profilesDoc = nextProfilesDoc
        GenericOkResponse(ok = true)
    }

    fun avatarFile(id: String): File = File(avatarsDir, "$id.jpg")

    // --- Board 1 Backup Import (`esp32tap-backup` format) ---

    /**
     * Idempotently imports a Board 1 `esp32tap-backup` JSON document containing `workouts`,
     * `history`, and `runs` arrays. Each element may be either:
     * - a hex-encoded `program_core::record` binary record (as produced by `GET /api/backup`), OR
     * - a plain JSON object (`SavedWorkout`, `HistoryEntry`, `RunRecord`).
     */
    fun importBoardBackupJson(rawJson: String): ImportResult = synchronized(lock) {
        val root = json.parseToJsonElement(rawJson).jsonObject
        var wCount = 0
        var hCount = 0
        var rCount = 0

        val workoutsList = workoutsDoc.workouts.toMutableList()
        val historyList = historyDoc.history.toMutableList()
        val runsList = historyDoc.runs.toMutableList()

        // 1. Workouts
        root["workouts"]?.jsonArray?.forEach { elem ->
            val decoded = decodeWorkoutBackupElement(elem) ?: return@forEach
            val prog = decoded.program ?: return@forEach
            val fp = programFingerprint(prog)
            val exists = workoutsList.any { w ->
                w.program != null && programFingerprint(w.program) == fp && w.name == decoded.name
            }
            if (!exists) {
                workoutsList += decoded
                wCount++
            }
        }

        // 2. History
        root["history"]?.jsonArray?.forEach { elem ->
            val decoded = decodeHistoryBackupElement(elem) ?: return@forEach
            val prog = decoded.program ?: return@forEach
            val fp = programFingerprint(prog)
            val exists = historyList.any { h ->
                h.program != null && programFingerprint(h.program) == fp && h.program.name == prog.name
            }
            if (!exists) {
                historyList += decoded
                hCount++
            }
        }

        // 3. Runs
        root["runs"]?.jsonArray?.forEach { elem ->
            val decoded = decodeRunBackupElement(elem) ?: return@forEach
            val exists = runsList.any { r ->
                r.programName == decoded.programName &&
                    abs(r.elapsed - decoded.elapsed) < 0.5 &&
                    abs(r.distance - decoded.distance) < 0.002 &&
                    abs(r.vertFeet - decoded.vertFeet) < 0.2 &&
                    r.endReason == decoded.endReason &&
                    r.startedAt == decoded.startedAt
            }
            if (!exists) {
                runsList += decoded
                rCount++
            }
        }

        if (wCount > 0) {
            val nextWorkoutsDoc = WorkoutsDoc(workouts = workoutsList)
            writeAtomic(workoutsFile, nextWorkoutsDoc)
            workoutsDoc = nextWorkoutsDoc
        }
        if (hCount > 0 || rCount > 0) {
            val nextHistoryDoc = historyDoc.copy(
                history = historyList.take(MAX_HISTORY),
                runs = runsList.take(MAX_RUNS),
            )
            writeAtomic(historyFile, nextHistoryDoc)
            historyDoc = nextHistoryDoc
        }
        ImportResult(workoutsImported = wCount, historyImported = hCount, runsImported = rCount)
    }

    private fun autoImportBoardBackupIfPresentLocked() {
        val importFile = File(filesDir, AUTO_IMPORT_FILENAME)
        if (!importFile.isFile) return
        runCatching {
            val content = importFile.readText(Charsets.UTF_8)
            importBoardBackupJson(content)
            val doneFile = File(filesDir, "$AUTO_IMPORT_FILENAME.imported")
            if (doneFile.exists()) doneFile.delete()
            if (!importFile.renameTo(doneFile)) {
                importFile.delete()
            }
        }
    }

    // --- Backup Binary Hex Decoders (matching `program_core::record`) ---

    private data class DecodedEntry(
        val id: String,
        val prompt: String,
        val source: String,
        val completed: Boolean,
        val lastInterval: Int,
        val lastElapsedSec: Int,
        val timesUsed: Int,
        val createdIso: String,
        val program: Program,
    )

    private fun decodeWorkoutBackupElement(elem: JsonElement): SavedWorkout? {
        return when (elem) {
            is JsonPrimitive -> {
                if (!elem.isString) return null
                val bytes = hexToBytes(elem.content) ?: return null
                val e = decodeBinaryEntry(bytes) ?: return null
                val totalDur = e.program.intervals.sumOf { it.duration }.roundToInt()
                SavedWorkout(
                    id = e.id.ifBlank { newId("w") },
                    name = e.program.name,
                    program = e.program,
                    createdAt = e.createdIso,
                    source = e.source,
                    prompt = e.prompt,
                    timesUsed = e.timesUsed,
                    totalDuration = totalDur,
                )
            }
            is JsonObject -> runCatching { json.decodeFromJsonElement(SavedWorkout.serializer(), elem) }.getOrNull()
            else -> null
        }
    }

    private fun decodeHistoryBackupElement(elem: JsonElement): HistoryEntry? {
        return when (elem) {
            is JsonPrimitive -> {
                if (!elem.isString) return null
                val bytes = hexToBytes(elem.content) ?: return null
                val e = decodeBinaryEntry(bytes) ?: return null
                val totalDur = e.program.intervals.sumOf { it.duration }
                HistoryEntry(
                    id = e.id.ifBlank { newId("h") },
                    prompt = e.prompt.ifBlank { null },
                    program = e.program,
                    createdAt = e.createdIso,
                    totalDuration = totalDur,
                    completed = e.completed,
                    lastInterval = e.lastInterval,
                    lastElapsed = e.lastElapsedSec.toDouble(),
                )
            }
            is JsonObject -> runCatching { json.decodeFromJsonElement(HistoryEntry.serializer(), elem) }.getOrNull()
            else -> null
        }
    }

    private fun decodeRunBackupElement(elem: JsonElement): RunRecord? {
        return when (elem) {
            is JsonPrimitive -> {
                if (!elem.isString) return null
                val bytes = hexToBytes(elem.content) ?: return null
                decodeBinaryRun(bytes)
            }
            is JsonObject -> runCatching { json.decodeFromJsonElement(RunRecord.serializer(), elem) }.getOrNull()
            else -> null
        }
    }

    private fun decodeBinaryEntry(b: ByteArray): DecodedEntry? {
        if (b.isEmpty()) return null
        val buf = ByteBuffer.wrap(b).order(ByteOrder.LITTLE_ENDIAN)
        fun u8(): Int? = if (buf.remaining() >= 1) buf.get().toInt() and 0xFF else null
        fun u32(): Long? = if (buf.remaining() >= 4) buf.int.toLong() and 0xFFFFFFFFL else null
        fun i32(): Int? = if (buf.remaining() >= 4) buf.int else null
        fun str(): String? {
            val len = u8() ?: return null
            if (buf.remaining() < len) return null
            val bytes = ByteArray(len)
            buf.get(bytes)
            return bytes.toString(Charsets.UTF_8)
        }

        val ver = u8() ?: return null
        val createdEpoch: Long = when (ver) {
            1 -> 0L
            2 -> {
                u8() ?: return null // profile
                u32() ?: return null
            }
            else -> return null
        }
        val sourceCode = u8() ?: return null
        val source = when (sourceCode) {
            1 -> "generated"
            2 -> "gpx"
            else -> "manual"
        }
        val completed = (u8() ?: return null) != 0
        val lastIv = (u32() ?: return null).toInt()
        val lastElapsed = (u32() ?: return null).toInt()
        val timesUsed = (u32() ?: return null).toInt()
        val id = str() ?: return null
        val prompt = str() ?: return null
        val manual = (u8() ?: return null) != 0
        val count = u8() ?: return null
        if (count <= 0 || count > 24) return null
        val name = str() ?: return null
        val intervals = mutableListOf<Interval>()
        repeat(count) {
            val ivName = str() ?: return null
            val dur = (u32() ?: return null).toDouble()
            val spdTenths = i32() ?: return null
            val incHalf = i32() ?: return null
            intervals += Interval(
                name = ivName,
                duration = dur,
                speed = spdTenths / 10.0,
                incline = incHalf / 2.0,
            )
        }
        val createdIso = if (createdEpoch > 0L) Instant.ofEpochSecond(createdEpoch).toString() else ""
        return DecodedEntry(
            id = id,
            prompt = prompt,
            source = source,
            completed = completed,
            lastInterval = lastIv,
            lastElapsedSec = lastElapsed,
            timesUsed = timesUsed,
            createdIso = createdIso,
            program = Program(name = name, manual = manual, intervals = intervals),
        )
    }

    private fun decodeBinaryRun(b: ByteArray): RunRecord? {
        if (b.isEmpty()) return null
        val buf = ByteBuffer.wrap(b).order(ByteOrder.LITTLE_ENDIAN)
        fun u8(): Int? = if (buf.remaining() >= 1) buf.get().toInt() and 0xFF else null
        fun u32(): Long? = if (buf.remaining() >= 4) buf.int.toLong() and 0xFFFFFFFFL else null
        fun u64(): Long? = if (buf.remaining() >= 8) buf.long else null
        fun str(): String? {
            val len = u8() ?: return null
            if (buf.remaining() < len) return null
            val bytes = ByteArray(len)
            buf.get(bytes)
            return bytes.toString(Charsets.UTF_8)
        }

        val ver = u8() ?: return null
        val startedEpoch: Long
        val endedEpoch: Long
        when (ver) {
            3 -> {
                startedEpoch = 0L
                endedEpoch = 0L
            }
            4 -> {
                u8() ?: return null // profile
                startedEpoch = u32() ?: return null
                endedEpoch = u32() ?: return null
            }
            else -> return null
        }
        val endReasonCode = u8() ?: return null
        val endReason = when (endReasonCode) {
            1 -> "user_stop"
            2 -> "program_complete"
            3 -> "disconnect"
            else -> "in_progress"
        }
        val programCompleted = (u8() ?: return null) != 0
        val isManual = (u8() ?: return null) != 0
        val elapsedSec = (u32() ?: return null).toDouble()
        val distMilli = (u32() ?: return null) / 1000.0
        val vertTenths = (u32() ?: return null) / 10.0
        val calsTenths = (u32() ?: return null) / 10.0
        u64() ?: return null // fingerprint
        val id = str() ?: return null
        val programName = str() ?: return null
        return RunRecord(
            id = id.ifBlank { newId("r") },
            startedAt = if (startedEpoch > 0L) Instant.ofEpochSecond(startedEpoch).toString() else null,
            endedAt = if (endedEpoch > 0L) Instant.ofEpochSecond(endedEpoch).toString() else null,
            elapsed = elapsedSec,
            distance = distMilli,
            vertFeet = vertTenths,
            calories = calsTenths,
            endReason = endReason,
            programName = programName.ifBlank { null },
            programCompleted = programCompleted,
            isManual = isManual,
        )
    }

    // --- Internal helpers ---

    private fun activeProfileLocked(): Profile? =
        profilesDoc.profiles.firstOrNull { it.id == profilesDoc.activeProfileId }
            ?: profilesDoc.profiles.firstOrNull()

    private fun enrichWorkout(w: SavedWorkout): SavedWorkout {
        val lastRun = w.lastRun ?: findLastRunForName(w.name)
        val usage = if (w.timesUsed > 0) "Used ${w.timesUsed}×" else ""
        return w.copy(
            lastRun = lastRun,
            lastRunText = lastRun?.let(::formatRunText) ?: w.lastRunText,
            usageText = usage,
        )
    }

    private fun enrichHistory(h: HistoryEntry): HistoryEntry {
        val prog = h.program
        val matchedWorkout = if (prog != null) {
            val fp = programFingerprint(prog)
            workoutsDoc.workouts.firstOrNull { w ->
                w.program != null && programFingerprint(w.program) == fp
            }
        } else {
            null
        }
        val lastRun = h.lastRun ?: prog?.name?.let(::findLastRunForName)
        return h.copy(
            saved = matchedWorkout != null,
            savedWorkoutId = matchedWorkout?.id,
            lastRun = lastRun,
            lastRunText = lastRun?.let(::formatRunText) ?: h.lastRunText,
        )
    }

    private fun findLastRunForName(name: String): RunRecord? =
        historyDoc.runs.firstOrNull { it.programName == name }

    private fun formatRunText(run: RunRecord): String {
        val mins = (run.elapsed / 60.0).roundToInt()
        val dist = "%.2f mi".format(run.distance)
        return "${mins}m · $dist"
    }

    private fun programFingerprint(p: Program): String =
        p.intervals.joinToString("|") { iv ->
            val spd = (iv.speed * 10.0).roundToInt()
            val inc = (iv.incline * 2.0).roundToInt()
            val dur = iv.duration.roundToInt()
            "$spd,$inc,$dur"
        }

    private fun newId(prefix: String): String =
        "$prefix-${UUID.randomUUID().toString().replace("-", "").take(10)}"

    private fun hexToBytes(hex: String): ByteArray? {
        val clean = hex.trim()
        if (clean.length % 2 != 0 || clean.isEmpty()) return null
        val out = ByteArray(clean.length / 2)
        for (i in out.indices) {
            val hi = Character.digit(clean[i * 2], 16)
            val lo = Character.digit(clean[i * 2 + 1], 16)
            if (hi < 0 || lo < 0) return null
            out[i] = ((hi shl 4) or lo).toByte()
        }
        return out
    }

    private inline fun <reified T> readJsonOrDefault(file: File, defaultProvider: () -> T): T {
        if (!file.isFile || file.length() == 0L) return defaultProvider()
        return runCatching {
            json.decodeFromString<T>(file.readText(Charsets.UTF_8))
        }.getOrElse { defaultProvider() }
    }

    private inline fun <reified T> writeAtomic(file: File, value: T) {
        file.parentFile?.mkdirs()
        val tmp = File(file.parentFile, "${file.name}.tmp")
        tmp.writeText(json.encodeToString(value), Charsets.UTF_8)
        if (!tmp.renameTo(file)) {
            tmp.copyTo(file, overwrite = true)
            tmp.delete()
        }
    }
}
