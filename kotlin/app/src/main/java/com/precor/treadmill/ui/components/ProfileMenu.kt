package com.precor.treadmill.ui.components

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.verticalScroll
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Add
import androidx.compose.material.icons.outlined.Check
import androidx.compose.material.icons.outlined.MonitorHeart
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.automirrored.outlined.Logout
import androidx.compose.material3.Icon
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.disabled
import androidx.compose.ui.semantics.onClick
import androidx.compose.ui.semantics.role
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.ui.theme.LegibleGlassPanel
import com.precor.treadmill.ui.theme.LegibleText
import com.precor.treadmill.ui.theme.LocalPrecorColors

/**
 * The lobby's profile menu, opened from the avatar: who's walking (switch profile or Guest,
 * add one), then the heart-rate monitor and Settings — the things the old side rail held.
 * A glass panel over the photo; the caller positions it and dismisses it on an outside tap.
 *
 * Profile switching is rejected by the server mid-session, so [switchingLocked] greys the
 * profile rows instead of letting a tap fail. "Log out" goes back to the start screen
 * (the profile picker) and ends nothing; [beltMoving] greys it, since leaving Home would
 * take the strip's Stop button off screen.
 */
@Composable
fun ProfileMenu(
    profiles: List<Profile>,
    activeProfileId: String?,
    guestMode: Boolean,
    hrmConnected: Boolean,
    switchingLocked: Boolean,
    beltMoving: Boolean,
    onSelectProfile: (Profile) -> Unit,
    onSwitchProfile: () -> Unit,
    onSelectGuest: () -> Unit,
    onAddProfile: () -> Unit,
    onOpenSettings: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val colors = LocalPrecorColors.current
    LegibleGlassPanel(
        accents = listOf(colors.text, colors.green),
        // It floats over other controls, not just the photo, so it gets a solid floor under
        // the solved glass; the sampler only sees the photo and would leave it see-through.
        modifier = modifier
            .width(340.dp)
            .background(colors.bg.copy(alpha = 0.72f), RoundedCornerShape(16.dp))
            // Taps on the panel's own gaps (header, divider, a locked row) stay in the menu
            // instead of falling through to the dismiss layer behind it.
            .pointerInput(Unit) { detectTapGestures { } },
        shape = RoundedCornerShape(16.dp),
    ) {
        Column(
            Modifier.verticalScroll(rememberScrollState()).padding(10.dp),
            verticalArrangement = Arrangement.spacedBy(2.dp),
        ) {
            LegibleText(
                text = "WHO'S WALKING",
                color = colors.text2,
                style = TextStyle(fontSize = 13.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.2.sp),
                modifier = Modifier.padding(start = 12.dp, top = 8.dp, bottom = 6.dp),
            )
            Column(Modifier.selectableGroup(), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                profiles.forEach { p ->
                    ProfileRow(
                        name = p.name.ifBlank { "Profile" },
                        selected = !guestMode && p.id == activeProfileId,
                        enabled = !switchingLocked,
                        onClick = { onSelectProfile(p) },
                    ) { ProfileAvatarCircle(profile = p, size = 36.dp) }
                }
                ProfileRow(
                    name = "Guest",
                    selected = guestMode,
                    enabled = !switchingLocked,
                    onClick = onSelectGuest,
                ) { ProfileAvatarCircle(profile = null, size = 36.dp) }
            }
            MenuRow(
                icon = Icons.AutoMirrored.Outlined.Logout,
                title = "Log out",
                detail = if (beltMoving) "Stop the belt first" else "Back to the start screen",
                enabled = !beltMoving,
                onClick = onSwitchProfile,
            )
            MenuRow(icon = Icons.Outlined.Add, title = "Add a profile", enabled = !switchingLocked, onClick = onAddProfile)
            Box(
                Modifier
                    .padding(horizontal = 12.dp, vertical = 6.dp)
                    .fillMaxWidth()
                    .height(1.dp)
                    .background(Color.White.copy(alpha = 0.30f)),
            )
            MenuRow(
                icon = Icons.Outlined.MonitorHeart,
                title = "Heart-rate monitor",
                detail = if (hrmConnected) "Connected" else "Not connected",
                detailColor = if (hrmConnected) colors.green else colors.text2,
                onClick = onOpenSettings,
            )
            MenuRow(
                icon = Icons.Outlined.Settings,
                title = "Settings",
                detail = "Connection, voice, units",
                onClick = onOpenSettings,
            )
        }
    }
}

@Composable
private fun ProfileRow(
    name: String,
    selected: Boolean,
    enabled: Boolean,
    onClick: () -> Unit,
    avatar: @Composable () -> Unit,
) {
    val colors = LocalPrecorColors.current
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .height(56.dp)
            .clip(RoundedCornerShape(12.dp))
            .background(if (selected) Color.White.copy(alpha = 0.14f) else Color.Transparent)
            // The current profile stays enabled (announced as selected, not disabled); tapping it is a no-op.
            .selectable(selected = selected, enabled = enabled, role = Role.RadioButton) { if (!selected) onClick() }
            .padding(horizontal = 12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        avatar()
        Spacer(Modifier.width(12.dp))
        LegibleText(
            text = name,
            color = if (enabled || selected) colors.text else colors.text3,
            style = TextStyle(fontSize = 17.sp, fontWeight = FontWeight.SemiBold),
            modifier = Modifier.weight(1f),
        )
        if (selected) {
            Icon(Icons.Outlined.Check, contentDescription = null, tint = colors.green, modifier = Modifier.size(22.dp))
        }
    }
}

@Composable
private fun MenuRow(
    icon: ImageVector,
    title: String,
    onClick: () -> Unit,
    detail: String? = null,
    detailColor: Color? = null,
    enabled: Boolean = true,
) {
    val colors = LocalPrecorColors.current
    val click = onClick
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .height(60.dp)
            .clip(RoundedCornerShape(12.dp))
            .clickable(enabled = enabled, role = Role.Button, onClick = onClick)
            .clearAndSetSemantics {
                contentDescription = listOfNotNull(title, detail).joinToString(", ")
                role = Role.Button
                if (!enabled) disabled()
                // A disabled row must not answer accessibility clicks either.
                if (enabled) this.onClick(label = null, action = { click(); true })
            }
            .padding(horizontal = 12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Box(Modifier.size(36.dp).clip(CircleShape), contentAlignment = Alignment.Center) {
            Icon(icon, contentDescription = null, tint = if (enabled) colors.text else colors.text3, modifier = Modifier.size(22.dp))
        }
        Spacer(Modifier.width(12.dp))
        Column(Modifier.weight(1f)) {
            LegibleText(
                text = title,
                color = if (enabled) colors.text else colors.text3,
                style = TextStyle(fontSize = 17.sp, fontWeight = FontWeight.SemiBold),
                maxLines = 1,
            )
            if (detail != null) {
                LegibleText(
                    text = detail,
                    color = detailColor ?: colors.text2,
                    style = TextStyle(fontSize = 14.sp),
                    maxLines = 1,
                )
            }
        }
    }
}
