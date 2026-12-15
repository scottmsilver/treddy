package com.precor.treadmill.ui.screens.profiles

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Add
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.ui.components.AddProfileDialog
import com.precor.treadmill.ui.components.ProfileAvatarCircle
import com.precor.treadmill.ui.screens.running.PhotoBackdrop
import com.precor.treadmill.ui.theme.LegibleFreeText
import com.precor.treadmill.ui.theme.LegibleGlassPanel
import com.precor.treadmill.ui.theme.LegibleText
import com.precor.treadmill.ui.theme.LocalOpacityGroup
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.theme.OpacityGroup
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import com.precor.treadmill.ui.util.haptic
import kotlinx.coroutines.delay
import org.koin.androidx.compose.koinViewModel
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * "Who's walking?" — the app's front door and where it returns after five idle minutes. Big
 * glass tiles over the same photo as Home and Run, drifting slowly so the screen reads as
 * awake from across the room.
 */
@Composable
fun ProfilePickerScreen(
    onProfileSelected: () -> Unit,
    viewModel: TreadmillViewModel = koinViewModel(),
) {
    val colors = LocalPrecorColors.current
    val context = LocalContext.current
    val profiles by viewModel.profiles.collectAsState()
    val activeProfile by viewModel.activeProfile.collectAsState()
    val guestMode by viewModel.guestMode.collectAsState()
    var showAddDialog by remember { mutableStateOf(false) }
    var errorMsg by remember { mutableStateOf<String?>(null) }
    var loading by remember { mutableStateOf(false) }
    // Confirmation dialog for switching during active session
    var pendingSwitch by remember { mutableStateOf<(() -> Unit)?>(null) }

    LaunchedEffect(Unit) {
        viewModel.fetchProfiles()
        viewModel.fetchActiveProfile()
    }

    val configuration = LocalConfiguration.current
    val tablet = configuration.screenWidthDp >= 600

    // A switch the server refuses mid-workout asks first, then ends the workout and retries.
    val onSwitchError: (String, () -> Unit) -> Unit = { err, retry ->
        loading = false
        if (err.contains("active session", ignoreCase = true) || err.contains("409", ignoreCase = true)) {
            pendingSwitch = {
                loading = true
                viewModel.stopAndReset { retry() }
            }
        } else {
            errorMsg = err
        }
    }
    val isActive: (Profile) -> Boolean = { p -> !guestMode && p.id.isNotBlank() && p.id == activeProfile?.id }
    // Select [profile]; a mid-workout refusal for the profile that is already active (its own
    // paused walk, e.g. tapped before the active-profile fetch landed) just carries on.
    val selectWithSwitchCheck: (Profile) -> Unit = { profile ->
        loading = true
        errorMsg = null
        val select: () -> Unit = {
            viewModel.selectProfile(
                id = profile.id,
                onSuccess = { loading = false; onProfileSelected() },
                onError = { loading = false; errorMsg = it },
            )
        }
        viewModel.selectProfile(
            id = profile.id,
            onSuccess = { loading = false; onProfileSelected() },
            onError = { err ->
                if (isActive(profile)) {
                    loading = false
                    onProfileSelected()
                } else {
                    onSwitchError(err, select)
                }
            },
        )
    }
    val pickProfile: (Profile) -> Unit = { profile ->
        haptic(context, 25)
        errorMsg = null
        if (isActive(profile)) {
            // Already theirs (e.g. back after the idle timeout): carry on, paused workout intact.
            onProfileSelected()
        } else {
            selectWithSwitchCheck(profile)
        }
    }
    val pickGuest: () -> Unit = {
        haptic(context, 25)
        errorMsg = null
        if (guestMode) {
            onProfileSelected()
        } else {
            loading = true
            val start: () -> Unit = {
                viewModel.startGuest(
                    onSuccess = { loading = false; onProfileSelected() },
                    onError = { loading = false; errorMsg = it },
                )
            }
            viewModel.startGuest(
                onSuccess = { loading = false; onProfileSelected() },
                onError = { err -> onSwitchError(err, start) },
            )
        }
    }

    PhotoBackdrop(drift = true) {
        Column(
            modifier = Modifier.fillMaxSize().systemBarsPadding(),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
        ) {
            LegibleFreeText(
                text = "Who's walking?",
                style = TextStyle(fontSize = if (tablet) 52.sp else 34.sp, fontWeight = FontWeight.Bold),
            )
            Spacer(Modifier.height(6.dp))
            LegibleFreeText(
                text = rememberClockLine(),
                style = TextStyle(fontSize = if (tablet) 20.sp else 16.sp, fontWeight = FontWeight.Medium),
            )
            Spacer(Modifier.height(if (tablet) 44.dp else 28.dp))

            val items = buildList {
                // Blank or repeated ids from the server would crash the keyed row; skip them.
                profiles.filter { it.id.isNotBlank() }.distinctBy { it.id }.forEach { add(PickerItem.UserProfile(it)) }
                add(PickerItem.Guest)
                add(PickerItem.AddProfile)
            }
            val tileWidth = pickerTileWidthDp(configuration.screenWidthDp, items.size, tablet).dp
            // Tablets scale height and avatar with the fitted width; phones keep their fixed size.
            val tileHeight = if (tablet) tileWidth * (280f / 220f) else 200.dp
            val avatarSize = if (tablet) tileWidth * 0.6f else 88.dp
            // Profiles load after Guest/Add are already showing; the row anchors on the first
            // visible tile, so without this the real profiles land scrolled off to the left.
            val rowState = rememberLazyListState()
            LaunchedEffect(items.firstOrNull()?.key) { rowState.scrollToItem(0) }
            // One opacity for every tile, so the row reads as one material whatever is behind each.
            CompositionLocalProvider(LocalOpacityGroup provides remember { OpacityGroup() }) {
            LazyRow(
                state = rowState,
                modifier = Modifier.fillMaxWidth(),
                contentPadding = PaddingValues(horizontal = 32.dp),
                horizontalArrangement = Arrangement.spacedBy(24.dp, Alignment.CenterHorizontally),
            ) {
                items(items, key = { it.key }) { item ->
                    when (item) {
                        is PickerItem.UserProfile -> PickerTile(
                            label = item.profile.name.ifBlank { "Profile" },
                            detail = if (isActive(item.profile)) "Last here" else null,
                            width = tileWidth,
                            height = tileHeight,
                            enabled = !loading,
                            onClick = { pickProfile(item.profile) },
                        ) { ProfileAvatarCircle(profile = item.profile, size = avatarSize) }
                        PickerItem.Guest -> PickerTile(
                            label = "Guest",
                            detail = "Jump right in",
                            width = tileWidth,
                            height = tileHeight,
                            enabled = !loading,
                            onClick = pickGuest,
                        ) { ProfileAvatarCircle(profile = null, size = avatarSize) }
                        PickerItem.AddProfile -> PickerTile(
                            label = "Add profile",
                            detail = null,
                            width = tileWidth,
                            height = tileHeight,
                            enabled = !loading,
                            quiet = true,
                            onClick = { haptic(context, 25); showAddDialog = true },
                        ) {
                            Box(
                                Modifier.size(avatarSize).clip(CircleShape),
                                contentAlignment = Alignment.Center,
                            ) {
                                Icon(
                                    Icons.Outlined.Add,
                                    contentDescription = null,
                                    tint = colors.text,
                                    modifier = Modifier.size(avatarSize * 0.45f),
                                )
                            }
                        }
                    }
                }
            }
            }

            Box(Modifier.height(72.dp), contentAlignment = Alignment.Center) {
                when {
                    loading -> CircularProgressIndicator(
                        modifier = Modifier.size(28.dp),
                        strokeWidth = 3.dp,
                        color = colors.green,
                    )
                    errorMsg != null -> LegibleGlassPanel(
                        accents = listOf(colors.text),
                        shape = RoundedCornerShape(12.dp),
                    ) {
                        LegibleText(
                            text = errorMsg.orEmpty(),
                            color = colors.text,
                            style = TextStyle(fontSize = 16.sp),
                            modifier = Modifier.padding(horizontal = 16.dp, vertical = 10.dp),
                        )
                    }
                }
            }
        }
    }

    if (pendingSwitch != null) {
        AlertDialog(
            onDismissRequest = { pendingSwitch = null },
            containerColor = colors.card,
            titleContentColor = colors.text,
            textContentColor = colors.text2,
            title = { Text("End the current workout?", fontWeight = FontWeight.Bold) }, // legible-exempt: dialog surface, not the photo
            text = { Text("A workout is still open on the treadmill. Switching ends it; it stays in Recent to resume later.") }, // legible-exempt: dialog surface
            confirmButton = {
                TextButton(onClick = {
                    val action = pendingSwitch
                    pendingSwitch = null
                    action?.invoke()
                }) {
                    Text("End & Switch", color = colors.red) // legible-exempt: dialog surface
                }
            },
            dismissButton = {
                TextButton(onClick = { pendingSwitch = null }) {
                    Text("Cancel", color = colors.text3) // legible-exempt: dialog surface
                }
            },
        )
    }

    if (showAddDialog) {
        AddProfileDialog(
            onDismiss = { showAddDialog = false },
            onCreateProfile = { name, color ->
                showAddDialog = false
                val initials = name.split(" ")
                    .filter { it.isNotBlank() }
                    .take(2)
                    .map { it.first().uppercaseChar() }
                    .joinToString("")
                    .ifEmpty { name.take(1).uppercase() }
                viewModel.createProfile(
                    name = name,
                    color = color,
                    initials = initials,
                    onSuccess = { profile -> selectWithSwitchCheck(profile) },
                    onError = { err -> errorMsg = err },
                )
            },
        )
    }
}

/** "Tuesday, December 15 · 7:42 AM", ticking on the minute. */
@Composable
private fun rememberClockLine(): String {
    val format = remember { SimpleDateFormat("EEEE, MMMM d · h:mm a", Locale.getDefault()) }
    var now by remember { mutableStateOf(Date()) }
    LaunchedEffect(Unit) {
        while (true) {
            delay(60_000L - System.currentTimeMillis() % 60_000L)
            now = Date()
        }
    }
    return format.format(now)
}

@Composable
private fun PickerTile(
    label: String,
    detail: String?,
    width: Dp,
    height: Dp,
    enabled: Boolean,
    onClick: () -> Unit,
    quiet: Boolean = false,
    avatar: @Composable () -> Unit,
) {
    val colors = LocalPrecorColors.current
    val shape = RoundedCornerShape(24.dp)
    LegibleGlassPanel(
        accents = listOf(colors.text, colors.text2),
        shape = shape,
        modifier = Modifier
            .width(width)
            .height(height)
            .alpha(if (quiet) 0.85f else 1f),
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .clip(shape)
                .clickable(enabled = enabled, role = Role.Button, onClickLabel = label, onClick = onClick)
                .padding(16.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
        ) {
            avatar()
            Spacer(Modifier.height(18.dp))
            LegibleText(
                text = label,
                color = colors.text,
                style = TextStyle(fontSize = 24.sp, fontWeight = FontWeight.SemiBold),
                maxLines = 1,
            )
            LegibleText(
                text = detail ?: " ",
                color = colors.text2,
                style = TextStyle(fontSize = 15.sp),
                maxLines = 1,
            )
        }
    }
}

private sealed class PickerItem(val key: String) {
    data class UserProfile(val profile: Profile) : PickerItem("profile-${profile.id}")
    data object Guest : PickerItem("guest")
    data object AddProfile : PickerItem("add-profile")
}

/**
 * Tile width that fits every tile on one screen when it can (32dp edges, 24dp gaps), never
 * wider than the full size and never smaller than still reads well; past that the row scrolls.
 */
internal fun pickerTileWidthDp(screenWidthDp: Int, tileCount: Int, tablet: Boolean): Int {
    val full = if (tablet) 220 else 150
    val floor = if (tablet) 170 else full // phone tiles don't shrink; their content needs it
    if (tileCount <= 0) return full
    val fit = (screenWidthDp - 2 * 32 - 24 * (tileCount - 1)) / tileCount
    return fit.coerceIn(floor, full)
}
