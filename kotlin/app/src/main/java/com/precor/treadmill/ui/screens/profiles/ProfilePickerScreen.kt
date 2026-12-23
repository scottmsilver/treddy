package com.precor.treadmill.ui.screens.profiles

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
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
import androidx.compose.foundation.lazy.itemsIndexed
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
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.positionInRoot
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.local.LocalTreadmillStore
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
import kotlin.math.sqrt

/**
 * "Who's walking?" — the app's front door and where it returns after five idle minutes. Big
 * glass tiles over the same still photo as Home and Run. Now and then a faint light crosses
 * the tiles and the last walker's tile glows softly, so the screen reads as awake.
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

    // A switch the store refuses mid-workout asks first, then ends the workout and retries.
    val onSwitchError: (String, () -> Unit) -> Unit = { err, retry ->
        loading = false
        if (endingWorkoutAllows(err)) {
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
                onError = { loading = false; errorMsg = switchErrorText(it) },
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
                    onError = { loading = false; errorMsg = switchErrorText(it) },
                )
            }
            viewModel.startGuest(
                onSuccess = { loading = false; onProfileSelected() },
                onError = { err -> onSwitchError(err, start) },
            )
        }
    }

    val items = buildList {
        // Blank or repeated ids in stored data would crash the keyed row; skip them.
        profiles.filter { it.id.isNotBlank() }.distinctBy { it.id }.forEach { add(PickerItem.UserProfile(it)) }
        add(PickerItem.Guest)
        add(PickerItem.AddProfile)
    }
    val tileWidth = pickerTileWidthDp(configuration.screenWidthDp, items.size, tablet).dp
    // Tablets scale height and avatar with the fitted width; phones keep their fixed size.
    val tileHeight = if (tablet) tileWidth * (280f / 220f) else 200.dp
    val avatarSize = if (tablet) tileWidth * 0.6f else 88.dp
    val lingerKey = items.firstOrNull { it is PickerItem.UserProfile && isActive(it.profile) }?.key
    // Tile tops, keyed by tile, in root coordinates; the pika perches on them.
    val tileTops = remember { mutableStateMapOf<String, Offset>() }
    var layerOrigin by remember { mutableStateOf(Offset.Zero) }
    PhotoBackdrop {
        Box(Modifier.fillMaxSize().onGloballyPositioned { layerOrigin = it.positionInRoot() }) {
        // Drawn first, so it passes behind the date and tucks its feet behind each tile's edge.
        // Feet sit 3dp below the tile's top edge, hidden by the glass, so it rests on it.
        val sink = with(LocalDensity.current) { 3.dp.toPx() }
        fun perchOf(top: Offset) = top - layerOrigin + Offset(0f, sink)
        PikaVisitor(
            perches = { tileTops.values.map(::perchOf) },
            lingerAt = { lingerKey?.let { tileTops[it] }?.let(::perchOf) },
            pikaWidth = tileWidth * 0.36f,
        )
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

            // Profiles load after Guest/Add are already showing; the row anchors on the first
            // visible tile, so without this the real profiles land scrolled off to the left.
            val rowState = rememberLazyListState()
            LaunchedEffect(items.firstOrNull()?.key) { rowState.scrollToItem(0) }
            val glintClock = rememberGlintClock(items.size)
            // One opacity for every tile, so the row reads as one material whatever is behind each.
            CompositionLocalProvider(LocalOpacityGroup provides remember { OpacityGroup() }) {
            LazyRow(
                state = rowState,
                modifier = Modifier.fillMaxWidth(),
                contentPadding = PaddingValues(horizontal = 32.dp),
                horizontalArrangement = Arrangement.spacedBy(24.dp, Alignment.CenterHorizontally),
            ) {
                itemsIndexed(items, key = { _, it -> it.key }) { index, item ->
                    DisposableEffect(item.key) { onDispose { tileTops.remove(item.key) } }
                    val perch = Modifier.onGloballyPositioned {
                        tileTops[item.key] = it.positionInRoot() + Offset(it.size.width / 2f, 0f)
                    }
                    when (item) {
                        is PickerItem.UserProfile -> PickerTile(
                            label = item.profile.name.ifBlank { "Profile" },
                            detail = if (isActive(item.profile)) "Last here" else null,
                            width = tileWidth,
                            height = tileHeight,
                            enabled = !loading,
                            modifier = perch,
                            glint = { glintPhase(glintClock.value, index) },
                            glow = isActive(item.profile),
                            onClick = { pickProfile(item.profile) },
                        ) { ProfileAvatarCircle(profile = item.profile, size = avatarSize) }
                        PickerItem.Guest -> PickerTile(
                            label = "Guest",
                            detail = "Jump right in",
                            width = tileWidth,
                            height = tileHeight,
                            enabled = !loading,
                            modifier = perch,
                            glint = { glintPhase(glintClock.value, index) },
                            onClick = pickGuest,
                        ) { ProfileAvatarCircle(profile = null, size = avatarSize) }
                        PickerItem.AddProfile -> PickerTile(
                            label = "Add profile",
                            detail = null,
                            width = tileWidth,
                            height = tileHeight,
                            enabled = !loading,
                            modifier = perch,
                            glint = { glintPhase(glintClock.value, index) },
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

/** The store refused the change only because someone is mid-workout. */
internal fun endingWorkoutAllows(error: String): Boolean = error == LocalTreadmillStore.WORKOUT_ACTIVE

/** What to show for a refused change of person. */
internal fun switchErrorText(error: String): String =
    if (error == LocalTreadmillStore.WORKOUT_ACTIVE) "A workout is still open. End it first." else error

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
    glint: () -> Float?,
    modifier: Modifier = Modifier,
    quiet: Boolean = false,
    glow: Boolean = false,
    avatar: @Composable () -> Unit,
) {
    val colors = LocalPrecorColors.current
    val shape = RoundedCornerShape(24.dp)
    val glowAlpha = if (glow) rememberGlowAlpha() else null
    LegibleGlassPanel(
        accents = listOf(colors.text, colors.text2),
        shape = shape,
        modifier = modifier
            .width(width)
            .height(height)
            .alpha(if (quiet) 0.85f else 1f),
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .clip(shape)
                .drawWithContent {
                    // Light first, then the avatar and name, so the glint never crosses the text.
                    glint()?.let { drawGlint(it) }
                    glowAlpha?.let { a ->
                        val stroke = 2.dp.toPx()
                        drawRoundRect(
                            color = colors.text.copy(alpha = a.value),
                            topLeft = Offset(stroke / 2, stroke / 2),
                            size = size.copy(width = size.width - stroke, height = size.height - stroke),
                            cornerRadius = CornerRadius(24.dp.toPx() - stroke / 2),
                            style = Stroke(width = stroke),
                        )
                    }
                    drawContent()
                }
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

/** One tile's pass of the light. */
internal const val GLINT_SWEEP_MS = 1_600

/** How much later each tile to the right catches it, so one light crosses the row. */
internal const val GLINT_STAGGER_MS = 220

/** Quiet time between passes. */
private const val GLINT_REST_MS = 8_000L

/** Brightest point of the band. Kept faint: it passes over the glass behind the names. */
private const val GLINT_PEAK_ALPHA = 0.10f

internal fun glintSweepTotalMs(tileCount: Int): Int =
    GLINT_SWEEP_MS + GLINT_STAGGER_MS * (tileCount - 1).coerceAtLeast(0)

/** Where the light is on tile [tileIndex], 0 entering to 1 leaving, or null when it isn't there. */
internal fun glintPhase(clockMs: Float, tileIndex: Int): Float? {
    if (clockMs < 0f) return null
    val phase = (clockMs - tileIndex * GLINT_STAGGER_MS) / GLINT_SWEEP_MS
    return phase.takeIf { it in 0f..1f }
}

/**
 * Milliseconds into the current pass of the light, or -1 between passes. Between passes the
 * light draws no frames; only the "Last here" glow keeps animating.
 */
@Composable
private fun rememberGlintClock(tileCount: Int): State<Float> {
    val clock = remember { Animatable(-1f) }
    LaunchedEffect(tileCount) {
        // A restart can land mid-pass (profiles arriving late); never leave the band parked.
        clock.snapTo(-1f)
        while (true) {
            delay(GLINT_REST_MS)
            val total = glintSweepTotalMs(tileCount)
            clock.snapTo(0f)
            clock.animateTo(total.toFloat(), tween(total, easing = LinearEasing))
            clock.snapTo(-1f)
        }
    }
    return clock.asState()
}

/** The last walker's tile edge, slowly brightening and dimming. */
@Composable
private fun rememberGlowAlpha(): State<Float> =
    rememberInfiniteTransition(label = "lastHereGlow").animateFloat(
        initialValue = 0.18f,
        targetValue = 0.45f,
        animationSpec = infiniteRepeatable(tween(2_400), RepeatMode.Reverse),
        label = "lastHereGlowAlpha",
    )

/** The band's gradient line, from its leading transparent edge to its trailing one. */
internal data class GlintBand(val startX: Float, val startY: Float, val endX: Float, val endY: Float)

/**
 * The band for [phase] 0 to 1 on a [width] x [height] tile. It is slanted, so it travels along
 * its own direction far enough to start wholly before the tile and end wholly past it.
 */
internal fun glintBand(phase: Float, width: Float, height: Float): GlintBand {
    val dx = width * 0.7f
    val dy = height * 0.35f
    val len = sqrt(dx * dx + dy * dy)
    if (len == 0f) return GlintBand(0f, 0f, 0f, 0f)
    val ux = dx / len
    val uy = dy / len
    val tileSpan = width * ux + height * uy // the tile's extent along the band's direction
    val c = -len / 2 + (tileSpan + len) * phase
    return GlintBand(ux * c - dx / 2, uy * c - dy / 2, ux * c + dx / 2, uy * c + dy / 2)
}

/** A soft diagonal band of light, crossing left to right as [phase] goes 0 to 1. */
private fun DrawScope.drawGlint(phase: Float) {
    val band = glintBand(phase, size.width, size.height)
    drawRect(
        brush = Brush.linearGradient(
            0f to Color.Transparent,
            0.5f to Color.White.copy(alpha = GLINT_PEAK_ALPHA),
            1f to Color.Transparent,
            start = Offset(band.startX, band.startY),
            end = Offset(band.endX, band.endY),
        ),
    )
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
