package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.*
import com.precor.treadmill.di.AppJson
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import java.io.File
import java.io.IOException
import java.time.Instant
import java.util.UUID
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * The tablet's own data, one directory per person:
 * - `files/local_store/device.json`: who is active, and whose workout is on the board
 * - `files/local_store/profiles/<uuid>/{profile,workouts,history,runs,prefs}.json` and `avatar.jpg`
 * - `files/local_store/guest/`: the same, for the current guest
 *
 * Reads and edits apply to whoever is active. A finished run goes to whoever started the session,
 * even if someone else is active by the time the board hands it over.
 *
 * Every write replaces its file in one step. [StoreMigration] converts the older layout, one set
 * of files shared by everyone, on the first start.
 */
class LocalTreadmillStore(
    private val filesDir: File,
    private val json: Json = AppJson,
    private val wallIsoNow: () -> String = { Instant.now().toString() },
) {
    companion object {
        const val STORE_DIR_NAME = "local_store"
        const val AUTO_IMPORT_FILENAME = "board1_backup_import.json"
        /** Why switching people was refused. */
        const val WORKOUT_ACTIVE = "workout active"
        private const val TAG = "LocalTreadmillStore"
        private const val DELETED_PREFIX = ".deleted-"
        private const val UNREADABLE_MARK = ".unreadable-"
    }

    data class ImportResult(
        val workoutsImported: Int,
        val historyImported: Int,
        val runsImported: Int,
    )

    /** A person and their finished runs, as sync sends them. */
    data class PersonRuns(val id: String, val name: String, val runs: List<RunRecord>)

    data class ResumeSlice(
        val entry: HistoryEntry,
        val walkedPrefix: List<Interval>,
        val remainingProgram: Program,
    )

    private val lock = Any()
    private val paths = StorePaths(filesDir)
    private val files = StoreFiles(json)
    private val migration = StoreMigration(filesDir, files)

    private var device = DeviceDoc()
    private val people = mutableMapOf<String, ProfileData>()
    private var guest = ProfileData(profile = null)
    private var guestUser = UserProfile()

    /** A migration that couldn't be written yet. Its data is in memory; every write tries it first. */
    private var pendingMigration: MigrationPlan? = null

    /** `device.json` on disk is behind [device]. */
    @Volatile private var deviceUnsaved = false

    /** Whose run was stored, or dropped, last; the board hasn't confirmed letting it go. */
    @Volatile private var recordedFor: String? = null

    /** Files that couldn't be read. Each is copied aside before anything replaces it. */
    private val unreadable = mutableSetOf<File>()

    private val _sessionLive = MutableStateFlow(false)

    /** The board is connected and a workout is running or paused on it. */
    val sessionLive: StateFlow<Boolean> = _sessionLive.asStateFlow()

    private val _prefs = MutableStateFlow(PersonPrefs())

    /** The settings of whoever is active, or the guest's. */
    val prefs: StateFlow<PersonPrefs> = _prefs.asStateFlow()

    private val _revision = MutableStateFlow(0)

    /** Moves whenever people, their data or who is active changes, so screens know to reload. */
    val revision: StateFlow<Int> = _revision.asStateFlow()
    private var published: List<Any?> = emptyList()

    private val _walker = MutableStateFlow(0)

    /** Moves when someone else steps up, but not when a guest becomes a person. Moves before [revision]. */
    val walker: StateFlow<Int> = _walker.asStateFlow()
    private var walkerId: String? = null

    init {
        change {
            val plan = migration.plan()
            if (plan == null) {
                load()
                bestEffort("clean up after the migration") { migration.cleanUp(device) }
            } else {
                device = plan.device
                plan.profiles.forEach { data -> data.profile?.let { people[it.id] = data } }
                pendingMigration = plan
                bestEffort("migrate") { commitMigration() }
            }
            autoImportBoardBackupIfPresent()
        }
    }

    /** Runs [block] under the lock, then tells screens once, so they never see it half done. */
    private inline fun <T> change(block: () -> T): T = synchronized(lock) {
        try {
            block()
        } finally {
            if (currentId() != walkerId) {
                if (walkerId != null) _walker.value++
                walkerId = currentId()
            }
            _prefs.value = current().prefs
            val now = listOf(currentId(), device.guestMode, people.toMap(), guest, guestUser)
            if (now != published) {
                published = now
                _revision.value++
            }
        }
    }

    // --- Loading and saving ---

    private fun load() {
        for (dir in paths.profiles.listFiles().orEmpty()) {
            val id = dir.name
            if (id.startsWith(DELETED_PREFIX)) dir.deleteRecursively()
            if (!dir.isDirectory || !StoreIds.isUuid(id)) continue
            // profile.json is written last, so a directory without one was never finished.
            if (!paths.profile(id).exists()) continue
            val profile = read(paths.profile(id), Profile(name = "Runner")).copy(id = id)
            people[id] = readData(id, profile)
        }
        guest = readData(GUEST_ID, null)
        val doc = read(paths.device, DeviceDoc())
        device = doc.copy(
            storeVersion = STORE_VERSION,
            installId = doc.installId.ifBlank { UUID.randomUUID().toString() },
            runToken = doc.runToken.ifBlank { UUID.randomUUID().toString() },
            // Only a lost device.json leaves this empty while there is no doubt whose tablet it is.
            activeProfileId = doc.activeProfileId?.takeIf { it in people } ?: people.keys.singleOrNull(),
        )
        if (device != doc) bestEffort("save device.json") { writeDevice(device) }
    }

    private fun readData(id: String, profile: Profile?) = ProfileData(
        profile = profile,
        workouts = read(paths.workouts(id), WorkoutsDoc()).workouts,
        history = read(paths.history(id), HistoryDoc()).history,
        runs = read(paths.runs(id), RunsDoc()).runs,
        prefs = PersonPrefs.from(read(paths.prefs(id), JsonObject(emptyMap()))),
    )

    private inline fun <reified T> read(file: File, default: T): T = when (val r = files.read<T>(file)) {
        is ReadResult.Ok -> r.value
        ReadResult.Missing -> default
        ReadResult.Corrupt -> default.also {
            unreadable += file
            warn("${file.path} can't be read; it will be kept beside its replacement")
        }
    }

    private fun commitMigration() {
        val plan = pendingMigration ?: return
        migration.commit(plan.copy(device = device, profiles = people.values.toList()))
        pendingMigration = null
    }

    /** Throws, changing nothing, unless [value] is safely on disk. */
    private inline fun <reified T> write(file: File, value: T) {
        commitMigration()
        if (file in unreadable) {
            file.copyTo(File(file.parentFile, "${file.name}$UNREADABLE_MARK${System.currentTimeMillis()}"))
            unreadable -= file
        }
        files.write(file, value)
    }

    private fun writeDevice(next: DeviceDoc) {
        write(paths.device, next)
        device = next
        deviceUnsaved = false
    }

    private fun writeProfile(next: Profile) {
        write(paths.profile(next.id), next)
        update(next.id) { it.copy(profile = next) }
    }

    private fun writeWorkouts(id: String, next: List<SavedWorkout>) {
        write(paths.workouts(id), WorkoutsDoc(next))
        update(id) { it.copy(workouts = next) }
    }

    private fun writeHistory(id: String, next: List<HistoryEntry>) {
        write(paths.history(id), HistoryDoc(next))
        update(id) { it.copy(history = next) }
    }

    private fun writeRuns(id: String, next: List<RunRecord>) {
        write(paths.runs(id), RunsDoc(next))
        update(id) { it.copy(runs = next) }
    }

    /**
     * For what follows the board: memory changes whatever happens to the disk, and the next
     * successful write of the same file persists it, since each one writes the whole document.
     */
    private fun keepHistory(id: String, next: List<HistoryEntry>) {
        update(id) { it.copy(history = next) }
        bestEffort("save history") { writeHistory(id, next) }
    }

    private fun keepDevice(next: DeviceDoc) {
        if (next == device && !deviceUnsaved) return
        device = next
        deviceUnsaved = true
        bestEffort("save device.json") { writeDevice(next) }
    }

    private inline fun bestEffort(what: String, block: () -> Unit) {
        try {
            block()
        } catch (e: Exception) {
            warn("Couldn't $what; keeping it in memory", e)
        }
    }

    private fun warn(message: String, e: Exception? = null) {
        runCatching { android.util.Log.w(TAG, message, e) }
    }

    // --- Who ---

    /** Whose data the screens show. With nobody chosen yet, that is the guest. */
    private fun currentId(): String = activeProfile()?.id ?: GUEST_ID

    private fun activeProfile(): Profile? =
        if (device.guestMode) null else device.activeProfileId?.let { people[it]?.profile }

    private fun data(id: String): ProfileData = if (id == GUEST_ID) guest else people[id] ?: ProfileData(profile = null)

    private fun current(): ProfileData = data(currentId())

    private fun update(id: String, change: (ProfileData) -> ProfileData) {
        if (id == GUEST_ID) guest = change(guest) else people[id]?.let { people[id] = change(it) }
    }

    private fun exists(id: String) = id == GUEST_ID || id in people

    // --- The session on the board ---

    /** A workout is running on the board. Whoever is active now gets its run. */
    fun noteSessionStarted() = synchronized(lock) {
        _sessionLive.value = true
        // Already set when the app reconnects to, or restarts during, a workout.
        keepDevice(device.copy(sessionOwnerProfileId = device.sessionOwnerProfileId ?: currentId()))
    }

    /** The workout is over. Its run is still to come, and the next workout may start before it does. */
    fun noteSessionEnded() = synchronized(lock) {
        _sessionLive.value = false
        // The board holds one run, so a workout that ends replaces an earlier one's.
        device.sessionOwnerProfileId?.let {
            keepDevice(device.copy(sessionOwnerProfileId = null, runOwnerProfileId = it))
        }
    }

    /** The board is idle and has no run to hand over. */
    fun noteNoRunComing() = synchronized(lock) {
        _sessionLive.value = false
        // Still set when the board let the run go without the app hearing so.
        val token = if (device.runOwnerProfileId != null) UUID.randomUUID().toString() else device.runToken
        recordedFor = null
        keepDevice(device.copy(sessionOwnerProfileId = null, runOwnerProfileId = null, runToken = token))
    }

    /** Tries again if the last change to `device.json` couldn't be written. Cheap when it could. */
    fun retryUnsaved() {
        if (deviceUnsaved) synchronized(lock) { keepDevice(device) }
    }

    /** A workout is going on, or its run hasn't been stored yet. */
    val sessionUnfinished: Boolean
        get() = synchronized(lock) {
            _sessionLive.value || device.sessionOwnerProfileId != null || device.runOwnerProfileId != null
        }

    /** The workout may be going on out of sight, so its owner stays. */
    fun noteLinkLost() = synchronized(lock) { _sessionLive.value = false }

    // --- Workouts ---

    fun getWorkouts(): List<SavedWorkout> = synchronized(lock) {
        val d = current()
        val lastRuns = lastRunsByName(d)
        d.workouts.map { enrichWorkout(it, lastRuns) }
    }

    fun getWorkoutById(id: String): SavedWorkout? = synchronized(lock) {
        val d = current()
        d.workouts.firstOrNull { it.id == id }?.let { enrichWorkout(it, lastRunsByName(d)) }
    }

    fun saveWorkout(request: SaveWorkoutRequest): SaveWorkoutResponse = change {
        val me = currentId()
        val d = data(me)
        val fromHistory = request.historyId?.let { hid -> d.history.firstOrNull { it.id == hid } }
        val program = request.program ?: fromHistory?.program
            ?: return SaveWorkoutResponse(ok = false, error = "No program to save")
        if (program.intervals.isEmpty()) {
            return SaveWorkoutResponse(ok = false, error = "Program has no intervals")
        }

        d.workouts.firstOrNull { sameProgram(it.program, program) && it.name == program.name }?.let {
            return SaveWorkoutResponse(ok = true, workout = enrichWorkout(it, lastRunsByName(d)))
        }

        val workout = SavedWorkout(
            id = UUID.randomUUID().toString(),
            name = program.name.ifBlank { "Workout" },
            program = program,
            createdAt = wallIsoNow(),
            source = request.source ?: if (fromHistory != null) "generated" else "manual",
            prompt = request.prompt ?: fromHistory?.prompt.orEmpty(),
            timesUsed = 0,
            lastUsed = null,
            totalDuration = program.intervals.sumOf { it.duration }.roundToInt(),
        )
        writeWorkouts(me, listOf(workout) + d.workouts)
        SaveWorkoutResponse(ok = true, workout = enrichWorkout(workout, lastRunsByName(d)))
    }

    fun renameWorkout(id: String, name: String): GenericOkResponse = change {
        val trimmed = name.trim().take(40)
        if (trimmed.isEmpty()) return GenericOkResponse(ok = false, error = "Name cannot be empty")
        val me = currentId()
        val workouts = data(me).workouts
        if (workouts.none { it.id == id }) return GenericOkResponse(ok = false, error = "Workout not found")
        writeWorkouts(
            me,
            workouts.map { if (it.id == id) it.copy(name = trimmed, program = it.program?.copy(name = trimmed)) else it },
        )
        GenericOkResponse(ok = true)
    }

    fun deleteWorkout(id: String): GenericOkResponse = change {
        val me = currentId()
        val workouts = data(me).workouts
        if (workouts.none { it.id == id }) return GenericOkResponse(ok = false, error = "Workout not found")
        writeWorkouts(me, workouts.filterNot { it.id == id })
        GenericOkResponse(ok = true)
    }

    fun markWorkoutUsed(id: String): SavedWorkout? = change {
        val me = currentId()
        val d = data(me)
        val cur = d.workouts.firstOrNull { it.id == id } ?: return null
        val used = cur.copy(timesUsed = cur.timesUsed + 1, lastUsed = wallIsoNow())
        val next = listOf(used) + d.workouts.filterNot { it.id == id }
        update(me) { it.copy(workouts = next) }
        bestEffort("save workouts") { writeWorkouts(me, next) }
        enrichWorkout(used, lastRunsByName(d))
    }

    // --- History & Runs ---

    fun getHistory(): List<HistoryEntry> = synchronized(lock) {
        val d = current()
        val lastRuns = lastRunsByName(d)
        val workouts = workoutsByFingerprint(d)
        d.history.map { enrichHistory(it, workouts, lastRuns) }
    }

    fun getHistoryById(id: String): HistoryEntry? = synchronized(lock) {
        val d = current()
        d.history.firstOrNull { it.id == id }?.let { enrichHistory(it, d) }
    }

    /** The active person's finished runs, newest first. */
    fun getRuns(): List<RunRecord> = synchronized(lock) { current().runs }

    /** Everyone on the tablet with their runs, from memory. Never the guest. */
    fun peopleAndRuns(): List<PersonRuns> = synchronized(lock) {
        people.values.mapNotNull { d -> d.profile?.let { PersonRuns(it.id, it.name, d.runs) } }.sortedBy { it.id }
    }

    /** Names this install, so ids made here stay different from another tablet's. */
    val installId: String get() = synchronized(lock) { device.installId }

    fun recordProgramLoaded(
        program: Program,
        prompt: String? = null,
    ): HistoryEntry = change {
        val me = currentId()
        val d = data(me)
        val totalDur = program.intervals.sumOf { it.duration }
        val prev = d.history.firstOrNull { isEntryFor(it, program) }
        val entry = prev?.copy(program = program, totalDuration = totalDur)
            ?: HistoryEntry(
                id = StoreIds.historyId(me, program),
                prompt = prompt,
                program = program,
                createdAt = wallIsoNow(),
                totalDuration = totalDur,
            )
        keepHistory(me, listOf(entry) + d.history.filterNot { it.id == entry.id })
        keepDevice(device.copy(activeHistoryId = entry.id, activeWalkedSec = 0.0))
        enrichHistory(entry, data(me))
    }

    /**
     * Notes that the workout now on the board was started from [historyId], with [walkedSec]
     * of it already walked (a resume sends the board only the rest).
     */
    fun markHistoryActive(historyId: String, walkedSec: Double) = synchronized(lock) {
        keepDevice(device.copy(activeHistoryId = historyId, activeWalkedSec = walkedSec.coerceAtLeast(0.0)))
    }

    /** The board's program no longer comes from history (Quick Start replaced it). */
    fun clearHistoryActive() = synchronized(lock) {
        keepDevice(device.copy(activeHistoryId = null, activeWalkedSec = 0.0))
    }

    /**
     * Stores a finished run for whoever started it and moves the matching history entry's resume
     * cursor. True once the run is safely on disk, or already was: only then may the board be told
     * to forget it. The history cursor is best-effort.
     */
    fun recordCompletedRun(
        run: RunRecord,
        program: Program? = null,
        lastInterval: Int = 0,
        lastElapsedSec: Double = run.elapsed,
    ): Boolean = change {
        val walker = device.runOwnerProfileId ?: device.sessionOwnerProfileId
        // Sent again, perhaps after someone else was picked: it stays with whoever has it.
        val holder = run.id.takeIf { it.isNotBlank() }
            ?.let { id -> (people.keys + GUEST_ID).firstOrNull { p -> data(p).runs.any { it.id == id } } }
        if (holder == null && walker == DEPARTED_GUEST_ID) {
            recordedFor = walker
            return true
        }
        val owner = holder ?: walker?.takeIf(::exists) ?: currentId()
        val runs = data(owner).runs
        val known = runs.indexOfFirst { isSameRun(it, run) }
        val stored = if (known >= 0) runs[known] else run.copy(id = run.id.ifBlank { UUID.randomUUID().toString() })
        try {
            // A run already there still counts as unsaved while a migration is only in memory.
            if (known < 0) writeRuns(owner, listOf(stored) + runs) else commitMigration()
        } catch (e: Exception) {
            warn("Couldn't save a finished run; the board keeps it", e)
            return false
        }
        // An older run sent again must not move the cursor of what was walked since.
        if (known <= 0) moveHistoryCursor(owner, stored, program, lastInterval, lastElapsedSec)
        recordedFor = owner
        true
    }

    /**
     * The board has let go of the run last passed to [recordCompletedRun]. Until then it may send
     * it again, so it keeps its id and its owner. A workout already going on keeps its own owner.
     */
    fun noteRunAcknowledged() {
        if (recordedFor != null) synchronized(lock) { letRunGo() }
    }

    private fun letRunGo() {
        val waiting = device.runOwnerProfileId
        keepDevice(
            device.copy(
                runToken = UUID.randomUUID().toString(),
                // Someone else's workout may have ended meanwhile; theirs is still to come.
                runOwnerProfileId = waiting?.takeIf { it != recordedFor },
                sessionOwnerProfileId = when {
                    !_sessionLive.value -> null
                    waiting != null -> device.sessionOwnerProfileId
                    // The end of the walker's workout and the start of this one both went unseen.
                    else -> currentId()
                },
            ),
        )
        recordedFor = null
    }

    /** Names a run from the board: the same each time it is sent, and different from any later run. */
    internal fun runId(key: BoardRunKey): String = synchronized(lock) { StoreIds.runId(device.runToken, key) }

    private fun isSameRun(a: RunRecord, b: RunRecord): Boolean =
        if (b.id.isNotBlank()) {
            a.id == b.id
        } else {
            b.endedAt != null && a.endedAt == b.endedAt && a.programName == b.programName &&
                a.endReason == b.endReason && abs(a.elapsed - b.elapsed) < 1.0 && abs(a.distance - b.distance) < 0.005
        }

    private fun moveHistoryCursor(owner: String, run: RunRecord, program: Program?, lastInterval: Int, lastElapsedSec: Double) {
        val history = data(owner).history
        val started = startedEntry(history, run, program)
        val entry = if (started != null) {
            // The run belongs to the workout that was started, however the board's copy was
            // reshaped on the way (a resume slice, a coach change): keep that workout and move
            // its cursor by what this run walked.
            val intervals = started.program?.intervals.orEmpty()
            val totalDur = intervals.sumOf { it.duration }
            val cursor = (device.activeWalkedSec + lastElapsedSec).coerceIn(0.0, totalDur)
            started.copy(
                totalDuration = totalDur,
                completed = run.programCompleted || (totalDur > 0 && cursor >= totalDur - 1.0),
                lastInterval = intervalIndexAt(intervals, cursor),
                lastElapsed = cursor,
            )
        } else {
            if (program == null || program.intervals.isEmpty()) return
            val totalDur = program.intervals.sumOf { it.duration }
            val base = history.firstOrNull { isEntryFor(it, program) }
                ?: HistoryEntry(
                    id = StoreIds.historyId(owner, program),
                    program = program,
                    createdAt = run.startedAt ?: wallIsoNow(),
                    totalDuration = totalDur,
                ).takeUnless { run.isManual }
                ?: return
            base.copy(
                completed = run.programCompleted || (totalDur > 0 && lastElapsedSec >= totalDur - 1.0),
                lastInterval = lastInterval,
                lastElapsed = lastElapsedSec.coerceAtLeast(0.0),
            )
        }
        val done = entry.copy(lastRun = run, lastRunText = formatRunText(run))
        keepHistory(owner, listOf(done) + history.filterNot { it.id == done.id })
    }

    /**
     * The entry the workout was started from, or null when this run is not it: a manual run,
     * or a program of another name (one loaded on the board by something other than this app).
     */
    private fun startedEntry(history: List<HistoryEntry>, run: RunRecord, program: Program?): HistoryEntry? {
        if (run.isManual) return null
        val id = device.activeHistoryId ?: return null
        val name = program?.name ?: run.programName ?: return null
        return history.firstOrNull { it.id == id }?.takeIf { it.program?.name == name }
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
        val d = current()
        val entry = d.history.firstOrNull { it.id == historyId } ?: return null
        val prog = entry.program ?: return null
        if (prog.intervals.isEmpty()) return null
        val elapsed = entry.lastElapsed.coerceAtLeast(0.0)
        if (entry.completed || elapsed <= 0.0) {
            return ResumeSlice(entry = enrichHistory(entry, d), walkedPrefix = emptyList(), remainingProgram = prog)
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
            entry = enrichHistory(entry, d),
            walkedPrefix = prefix,
            remainingProgram = prog.copy(intervals = remaining),
        )
    }

    // --- Settings ---

    /** The change applies even if it can't be saved; the next one saves both. */
    fun updatePrefs(edit: (PersonPrefs) -> PersonPrefs) = change {
        val me = currentId()
        val next = edit(data(me).prefs)
        update(me) { it.copy(prefs = next) }
        bestEffort("save settings") { write(paths.prefs(me), next) }
    }

    // --- User & Profiles ---

    /** The active person's weight and vest; the defaults, with a blank id, for a guest. */
    fun getUser(): UserProfile = synchronized(lock) { activeProfile()?.let(::userOf) ?: guestUser }

    fun updateUser(req: UpdateUserRequest): UserProfile = change {
        val active = activeProfile()
        if (active == null) {
            guestUser = guestUser.copy(
                weightLbs = req.weightLbs ?: guestUser.weightLbs,
                vestLbs = req.vestLbs ?: guestUser.vestLbs,
            )
            return guestUser
        }
        val next = active.copy(
            weightLbs = req.weightLbs?.toDouble() ?: active.weightLbs,
            vestLbs = req.vestLbs?.toDouble() ?: active.vestLbs,
        )
        writeProfile(next)
        userOf(next)
    }

    private fun userOf(p: Profile) =
        UserProfile(id = p.id, weightLbs = p.weightLbs.roundToInt(), vestLbs = p.vestLbs.roundToInt())

    /** Everyone on this tablet, by name. */
    fun getProfiles(): List<Profile> = synchronized(lock) {
        people.values.mapNotNull { it.profile }.sortedWith(compareBy({ it.name.lowercase() }, { it.id }))
    }

    fun getActiveProfile(): ActiveProfileResponse = synchronized(lock) {
        ActiveProfileResponse(profile = activeProfile(), guestMode = device.guestMode)
    }

    fun createProfile(req: CreateProfileRequest): Profile = change {
        val profile = newProfile(req.name, req.color, req.initials, req.weightLbs)
        addPerson(ProfileData(profile))
        profile
    }

    private fun newProfile(rawName: String, color: String?, rawInitials: String?, weightLbs: Double?): Profile {
        val name = rawName.trim().ifEmpty { "Runner" }.take(32)
        val initials = rawInitials?.trim()?.take(2)?.ifEmpty { null }
            ?: name.split(" ").filter { it.isNotBlank() }.take(2).joinToString("") { it.first().uppercase() }
        return Profile(
            id = UUID.randomUUID().toString(),
            name = name,
            color = color?.ifBlank { null } ?: "#d4c4a8",
            initials = initials,
            weightLbs = weightLbs ?: 154.0,
        )
    }

    /** `profile.json` goes last: without it the directory isn't a person yet. */
    private fun addPerson(d: ProfileData) {
        val profile = requireNotNull(d.profile)
        if (d.runs.isNotEmpty()) write(paths.runs(profile.id), RunsDoc(d.runs))
        if (d.history.isNotEmpty()) write(paths.history(profile.id), HistoryDoc(d.history))
        if (d.workouts.isNotEmpty()) write(paths.workouts(profile.id), WorkoutsDoc(d.workouts))
        if (d.prefs != PersonPrefs()) write(paths.prefs(profile.id), d.prefs)
        write(paths.profile(profile.id), profile)
        people[profile.id] = d
    }

    fun selectProfile(id: String): GenericOkResponse = change {
        if (id !in people) return GenericOkResponse(ok = false, error = "Profile not found")
        if (id != currentId()) {
            if (_sessionLive.value) return GenericOkResponse(ok = false, error = WORKOUT_ACTIVE)
            writeDevice(device.copy(activeProfileId = id, guestMode = false))
        }
        GenericOkResponse(ok = true)
    }

    /** Starts with nothing saved, unless a guest is already here. */
    fun startGuest(): GenericOkResponse = change {
        if (device.guestMode) return GenericOkResponse(ok = true)
        if (_sessionLive.value) return GenericOkResponse(ok = false, error = WORKOUT_ACTIVE)
        // With nobody chosen yet, what is there already belongs to whoever is choosing now.
        if (activeProfile() == null) {
            writeDevice(device.copy(guestMode = true))
        } else {
            fun left(owner: String?) = if (owner == GUEST_ID) DEPARTED_GUEST_ID else owner
            // Cleared first: a crash in between must not show the last guest's runs to this one.
            clearGuest()
            writeDevice(
                device.copy(
                    guestMode = true,
                    sessionOwnerProfileId = left(device.sessionOwnerProfileId),
                    runOwnerProfileId = left(device.runOwnerProfileId),
                ),
            )
        }
        GenericOkResponse(ok = true)
    }

    /** With [keepUnreadable], files that couldn't be read are set aside rather than deleted. */
    private fun clearGuest(keepUnreadable: Boolean = false) {
        val doomed = File(paths.root, "$DELETED_PREFIX$GUEST_ID")
        val keep = keepUnreadable && (
            unreadable.any { it.parentFile == paths.guest } ||
                paths.guest.list().orEmpty().any { UNREADABLE_MARK in it }
            )
        if (paths.guest.exists()) {
            doomed.deleteRecursively()
            val to = if (keep) File(paths.root, "$GUEST_ID$UNREADABLE_MARK${System.currentTimeMillis()}") else doomed
            if (!paths.guest.renameTo(to)) throw IOException("Can't clear ${paths.guest}")
            doomed.deleteRecursively()
        }
        guest = ProfileData(profile = null)
        guestUser = UserProfile()
        unreadable.removeAll { it.parentFile == paths.guest }
    }

    fun updateProfile(id: String, req: UpdateProfileRequest): Profile = change {
        val cur = profile(id) ?: throw IllegalArgumentException("Profile not found: $id")
        val next = cur.copy(
            name = req.name?.trim()?.take(32)?.ifEmpty { cur.name } ?: cur.name,
            color = req.color ?: cur.color,
            weightLbs = req.weightLbs?.toDouble() ?: cur.weightLbs,
            vestLbs = req.vestLbs?.toDouble() ?: cur.vestLbs,
        )
        writeProfile(next)
        next
    }

    private fun profile(id: String): Profile? = people[id]?.profile

    /** Deletes a person along with their runs, history and workouts. */
    fun deleteProfile(id: String): GenericOkResponse = change {
        if (id !in people) return GenericOkResponse(ok = false, error = "Profile not found")
        if (people.size <= 1) return GenericOkResponse(ok = false, error = "Cannot delete the last profile")
        // Their run may still be on the board.
        if (id == device.sessionOwnerProfileId || id == device.runOwnerProfileId) return GenericOkResponse(ok = false, error = WORKOUT_ACTIVE)
        commitMigration()
        // The rename is what deletes them; a crash later leaves only files the next start clears.
        val doomed = File(paths.profiles, "$DELETED_PREFIX$id")
        if (!paths.dir(id).renameTo(doomed)) throw IOException("Can't delete ${paths.dir(id)}")
        people -= id
        doomed.deleteRecursively()
        if (device.activeProfileId == id) keepDevice(device.copy(activeProfileId = getProfiles().first().id))
        GenericOkResponse(ok = true)
    }

    /** Gives what the guest did to a new person, or to [ConvertGuestRequest.intoProfileId]. */
    fun convertGuest(req: ConvertGuestRequest): Profile = change {
        val fromGuest = currentId() == GUEST_ID
        check(fromGuest || !_sessionLive.value) { WORKOUT_ACTIVE }
        val into = req.intoProfileId?.let { id ->
            people[id] ?: throw IllegalArgumentException("Profile not found: $id")
        }
        val moved = if (fromGuest) guest else ProfileData(profile = null)
        val base = into
            ?: ProfileData(newProfile(req.name, req.color, req.initials, req.weightLbs), prefs = moved.prefs)
        val profile = requireNotNull(base.profile)

        // History ids carry their owner's id, so the guest's entries get new ones.
        val newHistoryIds = moved.history.associate { h ->
            h.id to (h.program?.let { StoreIds.historyId(profile.id, it) } ?: h.id)
        }
        val movedHistory = moved.history.map { it.copy(id = newHistoryIds.getValue(it.id)) }
        val merged = ProfileData(
            profile = profile,
            workouts = (moved.workouts + base.workouts)
                .distinctBy { w -> w.program?.let { StoreIds.programFingerprint(it) to w.name } ?: w.id },
            history = (movedHistory + base.history).distinctBy { it.id },
            runs = (moved.runs + base.runs).distinctBy { it.id },
            prefs = base.prefs,
        )
        fun newOwner(owner: String?) = if (fromGuest && owner == GUEST_ID) profile.id else owner
        // Safe to repeat after a crash: the guest's files go only once the copy is complete.
        try {
            if (into == null) {
                addPerson(merged)
            } else if (moved.copy(prefs = PersonPrefs()) != ProfileData(profile = null)) {
                writeRuns(profile.id, merged.runs)
                writeHistory(profile.id, merged.history)
                writeWorkouts(profile.id, merged.workouts)
            }
            writeDevice(
                device.copy(
                    activeProfileId = profile.id,
                    guestMode = false,
                    activeHistoryId = device.activeHistoryId?.let { newHistoryIds[it] ?: it },
                    sessionOwnerProfileId = newOwner(device.sessionOwnerProfileId),
                    runOwnerProfileId = newOwner(device.runOwnerProfileId),
                ),
            )
            if (fromGuest) walkerId = profile.id
        } catch (e: IOException) {
            // The guest still has everything; don't leave a second copy with someone else.
            if (into == null) {
                people -= profile.id
                paths.dir(profile.id).deleteRecursively()
            } else {
                bestEffort("undo the merge") {
                    writeRuns(profile.id, base.runs)
                    writeHistory(profile.id, base.history)
                    writeWorkouts(profile.id, base.workouts)
                }
            }
            throw e
        }
        // Theirs now, so failing to tidy up is no reason to say it failed.
        if (fromGuest) bestEffort("clear the guest") { clearGuest(keepUnreadable = true) }
        profile
    }

    fun saveAvatar(id: String, bytes: ByteArray): GenericOkResponse = change {
        val cur = profile(id) ?: return GenericOkResponse(ok = false, error = "Profile not found")
        commitMigration()
        files.writeBytes(paths.avatar(id), bytes)
        writeProfile(cur.copy(hasAvatar = true, avatarVersion = System.currentTimeMillis()))
        GenericOkResponse(ok = true)
    }

    fun deleteAvatar(id: String): GenericOkResponse = change {
        val cur = profile(id) ?: return GenericOkResponse(ok = false, error = "Profile not found")
        writeProfile(cur.copy(hasAvatar = false, avatarVersion = System.currentTimeMillis()))
        paths.avatar(id).delete()
        GenericOkResponse(ok = true)
    }

    fun avatarFile(id: String): File = paths.avatar(id)

    // --- Board 1 Backup Import (`esp32tap-backup` format) ---

    /**
     * Adds what an `esp32tap-backup` JSON document holds (`workouts`, `history` and `runs`) to the
     * active person. Importing the same file again adds nothing.
     */
    fun importBoardBackupJson(rawJson: String): ImportResult = change { importInto(currentId(), rawJson) }

    private fun importInto(id: String, rawJson: String): ImportResult {
        val root = json.parseToJsonElement(rawJson).jsonObject
        val decoder = BoardBackupDecoder(json)
        val d = data(id)
        val workouts = d.workouts.toMutableList()
        val history = d.history.toMutableList()
        val runs = d.runs.toMutableList()

        root["workouts"]?.jsonArray?.mapNotNull(decoder::workout)?.forEach { w ->
            val program = w.program ?: return@forEach
            if (workouts.none { sameProgram(it.program, program) && it.name == w.name }) workouts += w
        }
        root["history"]?.jsonArray?.mapNotNull(decoder::history)?.forEach { h ->
            val program = h.program ?: return@forEach
            if (history.none { isEntryFor(it, program) }) history += h.copy(id = StoreIds.historyId(id, program))
        }
        root["runs"]?.jsonArray?.mapNotNull(decoder::run)?.forEach { r ->
            val known = runs.any {
                it.programName == r.programName &&
                    abs(it.elapsed - r.elapsed) < 0.5 &&
                    abs(it.distance - r.distance) < 0.002 &&
                    abs(it.vertFeet - r.vertFeet) < 0.2 &&
                    it.endReason == r.endReason &&
                    it.startedAt == r.startedAt
            }
            if (!known) runs += if (r.id.isBlank()) r.copy(id = UUID.randomUUID().toString()) else r
        }

        val result = ImportResult(workouts.size - d.workouts.size, history.size - d.history.size, runs.size - d.runs.size)
        if (result.workoutsImported > 0) writeWorkouts(id, workouts)
        if (result.historyImported > 0) writeHistory(id, history)
        if (result.runsImported > 0) writeRuns(id, runs)
        return result
    }

    private fun autoImportBoardBackupIfPresent() {
        val importFile = File(filesDir, AUTO_IMPORT_FILENAME)
        if (!importFile.isFile) return
        // With nobody to give it to, the file waits.
        val id = (device.migratedToProfileId ?: activeProfile()?.id)?.takeIf { it in people } ?: return
        bestEffort("import $AUTO_IMPORT_FILENAME") {
            importInto(id, importFile.readText(Charsets.UTF_8))
            val doneFile = File(filesDir, "$AUTO_IMPORT_FILENAME.imported")
            doneFile.delete()
            if (!importFile.renameTo(doneFile)) importFile.delete()
        }
    }

    // --- Derived fields ---

    private fun sameProgram(a: Program?, b: Program): Boolean =
        a != null && StoreIds.programFingerprint(a) == StoreIds.programFingerprint(b)

    private fun isEntryFor(h: HistoryEntry, program: Program): Boolean =
        h.program?.name == program.name && sameProgram(h.program, program)

    private fun lastRunsByName(d: ProfileData): Map<String, RunRecord> {
        val newest = HashMap<String, RunRecord>()
        for (r in d.runs) r.programName?.let { newest.putIfAbsent(it, r) }
        return newest
    }

    private fun workoutsByFingerprint(d: ProfileData): Map<String, SavedWorkout> {
        val first = HashMap<String, SavedWorkout>()
        for (w in d.workouts) w.program?.let { first.putIfAbsent(StoreIds.programFingerprint(it), w) }
        return first
    }

    private fun enrichWorkout(w: SavedWorkout, lastRuns: Map<String, RunRecord>): SavedWorkout {
        val lastRun = w.lastRun ?: lastRuns[w.name]
        return w.copy(
            lastRun = lastRun,
            lastRunText = lastRun?.let(::formatRunText) ?: w.lastRunText,
            usageText = if (w.timesUsed > 0) "Used ${w.timesUsed}×" else "",
        )
    }

    private fun enrichHistory(h: HistoryEntry, d: ProfileData) =
        enrichHistory(h, workoutsByFingerprint(d), lastRunsByName(d))

    private fun enrichHistory(
        h: HistoryEntry,
        workouts: Map<String, SavedWorkout>,
        lastRuns: Map<String, RunRecord>,
    ): HistoryEntry {
        val workout = h.program?.let { workouts[StoreIds.programFingerprint(it)] }
        val lastRun = h.lastRun ?: h.program?.name?.let(lastRuns::get)
        return h.copy(
            saved = workout != null,
            savedWorkoutId = workout?.id,
            lastRun = lastRun,
            lastRunText = lastRun?.let(::formatRunText) ?: h.lastRunText,
        )
    }

    private fun formatRunText(run: RunRecord): String {
        val mins = (run.elapsed / 60.0).roundToInt()
        val dist = "%.2f mi".format(run.distance)
        return "${mins}m · $dist"
    }
}
