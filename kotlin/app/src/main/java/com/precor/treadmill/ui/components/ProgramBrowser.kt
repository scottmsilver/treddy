package com.precor.treadmill.ui.components

import android.widget.Toast
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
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
 * Seeds [ProgramBrowser] on Frame 1 when returning from Running so there is no empty->populated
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

    @Synchronized
    fun get(key: String): Snapshot = entries[key] ?: Snapshot()

    @Synchronized
    fun updateWorkouts(key: String, workouts: List<SavedWorkout>) {
        val prev = entries[key] ?: Snapshot()
        entries[key] = prev.copy(workouts = workouts)
    }

    @Synchronized
    fun updateHistory(key: String, history: List<HistoryEntry>) {
        val prev = entries[key] ?: Snapshot()
        entries[key] = prev.copy(history = history)
    }
}

/**
 * Shared component that shows both My Workouts and Your Programs (history).
 * Use everywhere program lists are shown for consistent behavior.
 *
 * - lobby variant: lazy vertical list with headers, bidirectional refresh
 * - compact variant: delegates to HistoryList compact (lazy horizontal row)
 */
@Composable
fun ProgramBrowser(
    variant: String,
    onAfterLoad: () -> Unit = {},
    modifier: Modifier = Modifier,
    cacheKey: String = "default",
    isVisible: Boolean = true,
    api: TreadmillApi = koinInject(),
) {
    val colors = LocalPrecorColors.current
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val timelineState: ActiveRunTimelineState = koinInject()

    if (variant == "compact") {
        HistoryList(
            variant = "compact",
            onAfterLoad = onAfterLoad,
            modifier = modifier,
        )
        return
    }

    var workoutListKey by remember { mutableIntStateOf(0) }
    var historyListKey by remember { mutableIntStateOf(0) }

    val initialSnapshot = remember(cacheKey) { ProgramBrowserCache.get(cacheKey) }
    var workouts by remember(cacheKey) { mutableStateOf(initialSnapshot.workouts) }
    var history by remember(cacheKey) { mutableStateOf(initialSnapshot.history) }

    LaunchedEffect(isVisible, cacheKey, workoutListKey) {
        if (!isVisible) return@LaunchedEffect
        runCatching { withContext(Dispatchers.IO) { api.getWorkouts() } }
            .onSuccess { fresh ->
                if (fresh != workouts) workouts = fresh
                ProgramBrowserCache.updateWorkouts(cacheKey, fresh)
            }
            .onFailure {
                Toast.makeText(context, "Failed to load workouts", Toast.LENGTH_SHORT).show()
            }
    }

    LaunchedEffect(isVisible, cacheKey, historyListKey) {
        if (!isVisible) return@LaunchedEffect
        runCatching { withContext(Dispatchers.IO) { api.getHistory() } }
            .onSuccess { fresh ->
                if (fresh != history) history = fresh
                ProgramBrowserCache.updateHistory(cacheKey, fresh)
            }
            .onFailure { e ->
                android.util.Log.e("ProgramBrowser", "Failed to load history", e)
                Toast.makeText(context, "Failed to load history", Toast.LENGTH_SHORT).show()
            }
    }

    val handleLoadWorkout: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                timelineState.clear()
                val res = api.loadWorkout(id)
                if (res.ok) onAfterLoad()
            }.onFailure {
                Toast.makeText(context, "Failed to load workout", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleDeleteWorkout: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                val res = api.deleteWorkout(id)
                if (res.ok) {
                    val updated = workouts.filter { it.id != id }
                    workouts = updated
                    ProgramBrowserCache.updateWorkouts(cacheKey, updated)
                    historyListKey++
                }
            }.onFailure {
                Toast.makeText(context, "Failed to delete workout", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleLoadHistory: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                timelineState.clear()
                val res = api.loadFromHistory(id)
                if (res.ok) onAfterLoad()
            }.onFailure {
                Toast.makeText(context, "Failed to load program", Toast.LENGTH_SHORT).show()
            }
        }
    }

    val handleResumeHistory: (String) -> Unit = { id ->
        scope.launch {
            runCatching {
                timelineState.clear()
                api.resumeFromHistory(id)
                onAfterLoad()
            }.onFailure {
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
                val freshHistory = withContext(Dispatchers.IO) { api.getHistory() }
                history = freshHistory
                ProgramBrowserCache.updateHistory(cacheKey, freshHistory)
                workoutListKey++
            }.onFailure {
                Toast.makeText(context, "Failed to save workout", Toast.LENGTH_SHORT).show()
            }
        }
    }

    LazyColumn(
        modifier = modifier.fillMaxWidth(),
        contentPadding = PaddingValues(bottom = 16.dp),
    ) {
        item(key = "header_my_workouts", contentType = "header") {
            LegibleText(
                text = "MY WORKOUTS",
                color = colors.text3,
                style = TextStyle(fontSize = 13.sp, fontWeight = FontWeight.SemiBold, letterSpacing = 0.3.sp),
                modifier = Modifier.padding(start = 16.dp, top = 12.dp, bottom = 8.dp),
            )
        }
        if (workouts.isEmpty()) {
            item(key = "empty_workouts", contentType = "empty") {
                LegibleText(
                    text = "No saved workouts yet",
                    color = colors.text3,
                    style = TextStyle(fontSize = 13.sp),
                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
                )
            }
        } else {
            items(
                items = workouts,
                key = { "w_${it.id}" },
                contentType = { "workout" },
            ) { workout ->
                WorkoutCard(
                    workout = workout,
                    onLoad = { handleLoadWorkout(workout.id) },
                    onDelete = { handleDeleteWorkout(workout.id) },
                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 2.dp),
                )
            }
        }
        item(key = "header_your_programs", contentType = "header") {
            LegibleText(
                text = "YOUR PROGRAMS",
                color = colors.text3,
                style = TextStyle(fontSize = 13.sp, fontWeight = FontWeight.SemiBold, letterSpacing = 0.3.sp),
                modifier = Modifier.padding(start = 16.dp, top = 12.dp, bottom = 8.dp),
            )
        }
        items(
            items = history,
            key = { "h_${it.id}" },
            contentType = { "history" },
        ) { entry ->
            HistoryCard(
                entry = entry,
                variant = "lobby",
                onLoad = handleLoadHistory,
                onResume = handleResumeHistory,
                onToggleSave = handleToggleSaveHistory,
                modifier = Modifier.padding(horizontal = 16.dp, vertical = 2.dp),
            )
        }
    }
}
