package com.precor.treadmill.ui.components

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.models.Profile
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.koin.compose.koinInject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Loads a bitmap from a URL on a background thread.
 * Returns null on failure.
 */
@Composable
fun rememberAvatarBitmap(avatarUrl: String?): Bitmap? {
    var bitmap by remember(avatarUrl) { mutableStateOf<Bitmap?>(null) }
    LaunchedEffect(avatarUrl) {
        if (avatarUrl.isNullOrBlank()) {
            bitmap = null
            return@LaunchedEffect
        }
        bitmap = withContext(Dispatchers.IO) {
            try {
                val conn = URL(avatarUrl).openConnection() as HttpURLConnection
                conn.connectTimeout = 5000
                conn.readTimeout = 5000
                conn.useCaches = true
                conn.inputStream.use { BitmapFactory.decodeStream(it) }
            } catch (_: Exception) {
                null
            }
        }
    }
    return bitmap
}

internal fun profileColor(hex: String?): Color = try {
    Color(android.graphics.Color.parseColor(hex ?: "#d4c4a8"))
} catch (_: Exception) {
    Color(0xFFD4C4A8)
}

/**
 * A profile's round avatar: its uploaded picture when it has one, else its initials on its
 * color. Guest (no profile) shows "G" on a neutral warm grey.
 */
@Composable
fun ProfileAvatarCircle(
    profile: Profile?,
    size: Dp,
    modifier: Modifier = Modifier,
) {
    val serverPreferences: ServerPreferences = koinInject()
    val serverUrl by serverPreferences.serverUrl.collectAsState(initial = "")
    val avatarUrl = if (profile != null && profile.hasAvatar && serverUrl.isNotBlank()) {
        "${serverUrl.trimEnd('/')}/api/profiles/${profile.id}/avatar"
    } else {
        null
    }
    val bitmap = rememberAvatarBitmap(avatarUrl)
    Box(
        modifier = modifier
            .size(size)
            .clip(CircleShape)
            .background(if (profile != null) profileColor(profile.color) else Color(0xFF8E8A83)),
        contentAlignment = Alignment.Center,
    ) {
        if (bitmap != null) {
            Image(
                bitmap = bitmap.asImageBitmap(),
                contentDescription = null,
                contentScale = ContentScale.Crop,
                modifier = Modifier.fillMaxSize(),
            )
        } else {
            Text(
                text = profile?.initials ?: "G",
                fontSize = (size.value * 0.38f).sp,
                fontWeight = FontWeight.Bold,
                color = Color(0xFF1E1D1B), // dark initials on the light avatar fill, never on the photo
            )
        }
    }
}
