package com.precor.treadmill.ui.components

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Favorite
import androidx.compose.material.icons.outlined.FavoriteBorder
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.runtime.key
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.remote.models.HistoryEntry
import com.precor.treadmill.data.remote.models.isResumable
import com.precor.treadmill.data.remote.models.remainingOnResume
import com.precor.treadmill.ui.theme.LegibleGlassPanel
import com.precor.treadmill.ui.theme.LegibleText
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.draw.clip
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.util.fmtDur

/** Recent programs in one sideways-scrolling row. */
@Composable
fun HistoryRow(library: ProgramLibrary, modifier: Modifier = Modifier) {
    if (library.history.isEmpty()) return
    Column(modifier = modifier) {
        LegibleText(
            text = "RECENT PROGRAMS",
            color = LocalPrecorColors.current.text3,
            style = TextStyle(fontSize = 13.sp, fontWeight = FontWeight.SemiBold, letterSpacing = 0.3.sp),
            modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
        )
        LazyRow(
            contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            items(items = library.history, key = { it.id }) { entry ->
                HistoryCard(
                    entry = entry,
                    variant = "compact",
                    onLoad = library.loadHistory,
                    onResume = library.resumeHistory,
                    onToggleSave = library.toggleSaveHistory,
                )
            }
        }
    }
}

@Composable
internal fun HistoryCard(
    entry: HistoryEntry,
    variant: String,
    onLoad: (String) -> Unit,
    onResume: (String) -> Unit = {},
    onToggleSave: (HistoryEntry) -> Unit = {},
    modifier: Modifier = Modifier,
) {
    val colors = LocalPrecorColors.current
    val name = entry.program?.name?.ifBlank { "Workout" } ?: "Workout"
    val intervals = entry.program?.intervals?.size ?: 0
    val duration = fmtDur(entry.totalDuration.toInt())
    val canResume = entry.isResumable
    val resumeLabel = if (canResume) "Resume · ${fmtDur(entry.remainingOnResume)} left" else null
    val displayName = if (entry.completed) "$name \u2713" else name

    if (variant == "lobby") {
        LegibleGlassPanel(
            accents = listOf(colors.text, colors.text2, colors.green),
            modifier = modifier.fillMaxWidth(),
            shape = RoundedCornerShape(14.dp),
        ) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .height(76.dp)
                    .clip(RoundedCornerShape(14.dp))
                    .clickable(onClickLabel = "Start $name") { onLoad(entry.id) }
                    .padding(start = 16.dp, end = 6.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                WorkoutSpine(
                    intervals = entry.program?.intervals.orEmpty(),
                    progress = if (canResume && entry.totalDuration > 0) (entry.lastElapsed / entry.totalDuration).toFloat() else null,
                    modifier = Modifier.width(104.dp).height(34.dp),
                )
                Spacer(Modifier.width(16.dp))
                Column(modifier = Modifier.weight(1f)) {
                    LegibleText(
                        text = displayName,
                        color = colors.text,
                        style = TextStyle(fontSize = 17.sp, fontWeight = FontWeight.SemiBold),
                        maxLines = 1,
                    )
                    Spacer(Modifier.height(2.dp))
                    LegibleText(
                        text = listOfNotNull(
                            duration,
                            "$intervals interval${if (intervals != 1) "s" else ""}",
                            entry.lastRunText.takeIf { it.isNotBlank() },
                        ).joinToString(" \u00B7 "),
                        color = colors.text2,
                        style = TextStyle(fontSize = 14.sp),
                        maxLines = 1,
                    )
                }
                if (canResume) {
                    Box(
                        modifier = Modifier
                            .height(44.dp)
                            .clip(RoundedCornerShape(22.dp))
                            .clickable(onClickLabel = "Resume $name") { onResume(entry.id) }
                            .padding(horizontal = 12.dp),
                        contentAlignment = Alignment.Center,
                    ) {
                        LegibleText(
                            text = resumeLabel ?: "",
                            color = colors.green,
                            style = TextStyle(fontSize = 14.sp, fontWeight = FontWeight.Bold),
                            maxLines = 1,
                        )
                    }
                }
                IconButton(
                    onClick = { onToggleSave(entry) },
                    modifier = Modifier.size(44.dp),
                ) {
                    Icon(
                        imageVector = if (entry.saved) Icons.Filled.Favorite else Icons.Outlined.FavoriteBorder,
                        contentDescription = if (entry.saved) "Unsave $name" else "Save $name",
                        tint = if (entry.saved) colors.pink else colors.text2,
                        modifier = Modifier.size(20.dp),
                    )
                }
            }
        }
    } else {
        Column(
            modifier = modifier
                .width(140.dp)
                .background(
                    color = colors.card,
                    shape = MaterialTheme.shapes.medium,
                )
                .clickable { if (canResume) onResume(entry.id) else onLoad(entry.id) }
                .padding(12.dp),
        ) {
            Text(
                text = displayName,
                color = colors.text,
                fontSize = 13.sp,
                fontWeight = FontWeight.SemiBold,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
            Spacer(Modifier.height(4.dp))
            Text(
                text = if (canResume) resumeLabel ?: "" else "$duration \u00B7 $intervals interval${if (intervals != 1) "s" else ""}",
                color = if (canResume) colors.green else colors.text3,
                fontSize = 11.sp,
            )
        }
    }
}
