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
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.getValue
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import com.precor.treadmill.data.local.LocalTreadmillStore
import java.io.File
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.remote.models.Profile
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/** `<filesDir>/local_store/avatars/<id>.jpg`; the same layout [LocalTreadmillStore] writes. */
fun avatarFile(filesDir: File, profileId: String): File {
    require(profileId.isNotEmpty() && '/' !in profileId && '\\' !in profileId && ".." !in profileId) {
        "invalid profile id"
    }
    return File(File(File(filesDir, LocalTreadmillStore.STORE_DIR_NAME), LocalTreadmillStore.AVATARS_DIR), "$profileId.jpg")
}

/** Decodes the stored avatar, or null if it is missing, empty, unreadable or the id is invalid. */
internal fun decodeAvatar(filesDir: File, profileId: String): Bitmap? = try {
    val f = avatarFile(filesDir, profileId)
    if (!f.isFile || f.length() == 0L) null else BitmapFactory.decodeFile(f.path)
} catch (_: Exception) {
    null
}

/**
 * Loads a profile's avatar from the tablet's own files on a background thread.
 * [version] changes whenever the avatar is replaced, forcing a reload.
 */
@Composable
fun rememberAvatarBitmap(profileId: String?, version: Long): Bitmap? {
    val filesDir = LocalContext.current.filesDir
    var bitmap by remember(profileId, version) { mutableStateOf<Bitmap?>(null) }
    LaunchedEffect(profileId, version) {
        bitmap = if (profileId.isNullOrBlank()) null
        else withContext(Dispatchers.IO) { decodeAvatar(filesDir, profileId) }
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
    val bitmap = rememberAvatarBitmap(
        profileId = profile?.takeIf { it.hasAvatar }?.id,
        version = profile?.avatarVersion ?: 0L,
    )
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
