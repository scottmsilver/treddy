package com.precor.treadmill.ui.components

import android.widget.Toast
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.items
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.HistoryEntry
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.data.remote.models.SaveWorkoutRequest
import com.precor.treadmill.data.remote.models.SavedWorkout
import com.precor.treadmill.ui.theme.LegibleText
import com.precor.treadmill.ui.theme.LocalPrecorColors
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.koin.compose.koinInject

/**
 * Lightweight, profile-keyed in-memory snapshot of Lobby's saved workouts and history.
 * Seeds the lists on Frame 1 when returning from Running so there is no empty->populated
 * layout jump, while [LaunchedEffect] still refreshes off the main thread in the background.
 */
internal object ProgramBrowserCache {
    private const val MAX_PROFILES = 4

    data class Snapshot(
        val workouts: List<SavedWorkout> = emptyList(),
        val history: List<HistoryEntry> = emptyList(),
    )

    private val entries = object : LinkedHashMap<String, Snapshot>(MAX_PROFILES + 1, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, Snapshot>?): Boolean =
            size > MAX_PROFILES
    }

    /** Someone else is walking: the next guest shares the last one's key. */
    @Synchronized
    fun clear() = entries.clear()

    @Synchronized
    fun get(key: String): Snapshot = entries[key] ?: Snapshot()

    @Synchronized
    fun put(key: String, snapshot: Snapshot) {
        entries[key] = snapshot
    }
}

/**
 * The active profile's saved workouts and program history, plus the actions on them, loaded
 * off the main thread and seeded from [ProgramBrowserCache]. Shared by the lobby's lists and
 * its resume tile so both read one fetch.
 */
@Stable
class ProgramLibrary internal constructor(
    val workouts: List<SavedWorkout>,
    val history: List<HistoryEntry>,
    val loadWorkout: (String) -> Unit,
    val deleteWorkout: (String) -> Unit,
    val loadHistory: (String) -> Unit,
    val resumeHistory: (String) -> Unit,
    val toggleSaveHistory: (HistoryEntry) -> Unit,
)

/** Whose lists these are, as [rememberProgramLibrary] names them. */
fun libraryOwner(active: Profile?): String = active?.id ?: "guest"

@Composable
fun rememberProgramLibrary(
    onAfterLoad: () -> Unit,
    owner: String,
    isVisible: Boolean = true,
    api: TreadmillApi = koinInject(),
): ProgramLibrary {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val timelineState: ActiveRunTimelineState = koinInject()
    // The handlers below are remembered with the library, so they call the latest callback.
    val currentOnAfterLoad by rememberUpdatedState(onAfterLoad)

    var lists by remember(owner) { mutableStateOf(ProgramBrowserCache.get(owner)) }
    val revision by api.revision.collectAsState()

    LaunchedEffect(isVisible, owner, revision) {
        if (!isVisible) return@LaunchedEffect
        runCatching { withContext(Dispatchers.IO) { loadLists(api, owner) } }
            .onSuccess { fresh ->
                if (fresh == null || api.revision.value != revision) return@onSuccess // another load follows
                lists = fresh
                ProgramBrowserCache.put(owner, fresh)
            }
            .onFailure { e ->
                if (e is kotlinx.coroutines.CancellationException) throw e
                android.util.Log.e("ProgramBrowser", "Failed to load workouts", e)
                Toast.makeText(context, "Failed to load workouts", Toast.LENGTH_SHORT).show()
            }
    }

    val handleLoadWorkout: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                val res = api.loadWorkout(id)
                if (res.ok) {
                    timelineState.clear()
                    currentOnAfterLoad()
                }
            }.onFailure { e ->
                if (e is kotlinx.coroutines.CancellationException) throw e
                Toast.makeText(context, "Failed to load workout", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleDeleteWorkout: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                api.deleteWorkout(id)
            }.onFailure {
                Toast.makeText(context, "Failed to delete workout", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleLoadHistory: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                val res = api.loadFromHistory(id)
                if (res.ok) {
                    timelineState.clear()
                    currentOnAfterLoad()
                }
            }.onFailure { e ->
                if (e is kotlinx.coroutines.CancellationException) throw e
                Toast.makeText(context, "Failed to load program", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleResumeHistory: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                api.resumeFromHistory(id)
                currentOnAfterLoad()
            }.onFailure { e ->
                if (e is kotlinx.coroutines.CancellationException) throw e
                Toast.makeText(context, "Failed to resume program", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleToggleSaveHistory: (HistoryEntry) -> Unit = { entry ->
        scope.launch {
            runCatching {
                if (entry.saved && entry.savedWorkoutId != null) {
                    api.deleteWorkout(entry.savedWorkoutId)
                } else {
                    val res = api.saveWorkout(SaveWorkoutRequest(historyId = entry.id))
                    if (!res.ok) {
                        Toast.makeText(context, "Failed to save workout", Toast.LENGTH_SHORT).show()
                        return@launch
                    }
                }
            }.onFailure {
                Toast.makeText(context, "Failed to save workout", Toast.LENGTH_SHORT).show()
            }
        }
    }

    // A new library only when the lists (or the profile) change, so the lobby's once-a-second
    // status ticks don't recompose both columns.
    return remember(lists, owner) {
        ProgramLibrary(
            workouts = lists.workouts,
            history = lists.history,
            loadWorkout = handleLoadWorkout,
            deleteWorkout = handleDeleteWorkout,
            loadHistory = handleLoadHistory,
            resumeHistory = handleResumeHistory,
            toggleSaveHistory = handleToggleSaveHistory,
        )
    }
}

/** [owner]'s lists, or null if anything changed meanwhile: they could be someone else's, or a mix. */
internal suspend fun loadLists(api: TreadmillApi, owner: String): ProgramBrowserCache.Snapshot? {
    val revision = api.revision.value
    val lists = ProgramBrowserCache.Snapshot(api.getWorkouts(), api.getHistory())
    return lists.takeIf { libraryOwner(api.getActiveProfile().profile) == owner && api.revision.value == revision }
}

/** My Workouts then Recent, in one scrolling column (portrait). */
@Composable
fun ProgramLibraryList(library: ProgramLibrary, modifier: Modifier = Modifier) {
    LazyColumn(
        modifier = modifier.fillMaxWidth(),
        contentPadding = PaddingValues(bottom = 16.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        item(key = "header_my_workouts", contentType = "header") { LibraryHeader("MY WORKOUTS") }
        workoutItems(library)
        item(key = "header_recent", contentType = "header") { LibraryHeader("RECENT") }
        historyItems(library)
    }
}

/** My Workouts and Recent side by side, each scrolling on its own (landscape). */
@Composable
fun ProgramLibraryColumns(library: ProgramLibrary, modifier: Modifier = Modifier) {
    Row(modifier = modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(28.dp)) {
        Column(Modifier.weight(1f)) {
            LibraryHeader("MY WORKOUTS")
            LazyColumn(
                contentPadding = PaddingValues(bottom = 16.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) { workoutItems(library) }
        }
        Column(Modifier.weight(1f)) {
            LibraryHeader("RECENT")
            LazyColumn(
                contentPadding = PaddingValues(bottom = 16.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) { historyItems(library) }
        }
    }
}

@Composable
private fun LibraryHeader(text: String) {
    val colors = LocalPrecorColors.current
    LegibleText(
        text = text,
        color = colors.text2,
        style = TextStyle(fontSize = 14.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.2.sp),
        modifier = Modifier.padding(start = 4.dp, top = 4.dp, bottom = 10.dp),
    )
}

private fun LazyListScope.workoutItems(library: ProgramLibrary) {
    if (library.workouts.isEmpty()) {
        item(key = "empty_workouts", contentType = "empty") {
            LegibleText(
                text = "No saved workouts yet. Tap the heart on a recent one to keep it here.",
                color = LocalPrecorColors.current.text2,
                style = TextStyle(fontSize = 15.sp),
                modifier = Modifier.padding(horizontal = 4.dp, vertical = 8.dp),
            )
        }
    } else {
        items(items = library.workouts, key = { "w_${it.id}" }, contentType = { "workout" }) { workout ->
            WorkoutCard(
                workout = workout,
                onLoad = { library.loadWorkout(workout.id) },
                onDelete = { library.deleteWorkout(workout.id) },
            )
        }
    }
}

private fun LazyListScope.historyItems(library: ProgramLibrary) {
    items(items = library.history, key = { "h_${it.id}" }, contentType = { "history" }) { entry ->
        HistoryCard(
            entry = entry,
            variant = "lobby",
            onLoad = library.loadHistory,
            onResume = library.resumeHistory,
            onToggleSave = library.toggleSaveHistory,
        )
    }
}
