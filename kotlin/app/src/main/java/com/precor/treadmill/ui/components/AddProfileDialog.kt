package com.precor.treadmill.ui.components

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.ui.components.rememberAvatarBitmap
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.util.haptic
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.koin.androidx.compose.koinViewModel
import org.koin.compose.koinInject
import java.net.HttpURLConnection
import java.net.URL

/** Avatar colors from the warm muted palette. */
private val AVATAR_COLORS = listOf(
    "#d4c4a8", // tan
    "#b8c9d4", // blue-gray
    "#c9b8b0", // rose
    "#b0c9b8", // sage
    "#c4b8d4", // lavender
)

private fun parseHexColor(hex: String): Color {
    return try {
        Color(android.graphics.Color.parseColor(hex))
    } catch (_: Exception) {
        Color(android.graphics.Color.parseColor("#d4c4a8"))
    }
}

/** Name and color for a new profile. Shown over a solid dialog surface, never on the photo. */
@Composable
fun AddProfileDialog(
    onDismiss: () -> Unit,
    onCreateProfile: (name: String, color: String) -> Unit,
) {
    val colors = LocalPrecorColors.current
    var name by remember { mutableStateOf("") }
    var selectedColor by remember { mutableStateOf(AVATAR_COLORS[0]) }

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = colors.card,
        titleContentColor = colors.text,
        textContentColor = colors.text2,
        title = {
            Text(
                text = "New Profile",
                fontWeight = FontWeight.Bold,
            )
        },
        text = {
            Column(
                verticalArrangement = Arrangement.spacedBy(16.dp),
            ) {
                OutlinedTextField(
                    value = name,
                    onValueChange = { name = it.take(24) },
                    modifier = Modifier.fillMaxWidth(),
                    label = { Text("Name") },
                    singleLine = true,
                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
                    keyboardActions = KeyboardActions(
                        onDone = {
                            if (name.isNotBlank()) onCreateProfile(name.trim(), selectedColor)
                        },
                    ),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedBorderColor = colors.green,
                        unfocusedBorderColor = colors.separator,
                        cursorColor = colors.green,
                        focusedLabelColor = colors.green,
                        unfocusedLabelColor = colors.text3,
                        focusedTextColor = colors.text,
                        unfocusedTextColor = colors.text,
                    ),
                )

                // Color picker
                Text(
                    text = "Color",
                    fontSize = 13.sp,
                    color = colors.text3,
                )
                Row(
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    AVATAR_COLORS.forEach { hex ->
                        val avatarColor = parseHexColor(hex)
                        val isSelected = hex == selectedColor
                        Box(
                            modifier = Modifier
                                .size(40.dp)
                                .clip(CircleShape)
                                .background(avatarColor)
                                .then(
                                    if (isSelected) {
                                        Modifier.border(3.dp, colors.green, CircleShape)
                                    } else {
                                        Modifier
                                    }
                                )
                                .clickable { selectedColor = hex },
                        )
                    }
                }
            }
        },
        confirmButton = {
            TextButton(
                onClick = {
                    if (name.isNotBlank()) onCreateProfile(name.trim(), selectedColor)
                },
                enabled = name.isNotBlank(),
            ) {
                Text(
                    text = "Create",
                    color = if (name.isNotBlank()) colors.green else colors.text4,
                )
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text("Cancel", color = colors.text3)
            }
        },
    )
}
