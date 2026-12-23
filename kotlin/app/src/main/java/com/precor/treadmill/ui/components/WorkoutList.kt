package com.precor.treadmill.ui.components

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Close
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.remote.models.SavedWorkout
import com.precor.treadmill.ui.theme.LegibleGlassPanel
import com.precor.treadmill.ui.theme.LegibleText
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.draw.clip
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.util.fmtDur

@Composable
internal fun WorkoutCard(
    workout: SavedWorkout,
    onLoad: () -> Unit,
    onDelete: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val colors = LocalPrecorColors.current
    val name = workout.name.ifBlank { "Workout" }
    val intervals = workout.program?.intervals?.size ?: 0
    val totalSecs = workout.program?.intervals?.sumOf { it.duration }?.toInt() ?: 0
    val duration = fmtDur(totalSecs)

    LegibleGlassPanel(
        accents = listOf(colors.text, colors.text2),
        modifier = modifier.fillMaxWidth(),
        shape = RoundedCornerShape(14.dp),
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .height(76.dp)
                .clip(RoundedCornerShape(14.dp))
                .clickable(onClickLabel = "Start $name") { onLoad() }
                .padding(start = 16.dp, end = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            WorkoutSpine(
                intervals = workout.program?.intervals.orEmpty(),
                modifier = Modifier.width(104.dp).height(34.dp),
            )
            Spacer(Modifier.width(16.dp))
            Column(modifier = Modifier.weight(1f)) {
                LegibleText(
                    text = name,
                    color = colors.text,
                    style = TextStyle(fontSize = 17.sp, fontWeight = FontWeight.SemiBold),
                    maxLines = 1,
                )
                Spacer(Modifier.height(2.dp))
                LegibleText(
                    text = listOf(
                        duration,
                        "$intervals interval${if (intervals != 1) "s" else ""}",
                        workout.usageText.ifBlank { "Never used" },
                    ).joinToString(" \u00B7 "),
                    color = colors.text2,
                    style = TextStyle(fontSize = 14.sp),
                    maxLines = 1,
                )
            }
            IconButton(
                onClick = onDelete,
                modifier = Modifier.size(44.dp),
            ) {
                Icon(
                    imageVector = Icons.Outlined.Close,
                    contentDescription = "Delete $name",
                    tint = colors.text2,
                    modifier = Modifier.size(18.dp),
                )
            }
        }
    }
}
