package com.precor.treadmill.ui.components

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxScope
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.ui.theme.LegibleGlassPanel

/**
 * A glass surface whose brand color is its scrim: [LegibleGlassPanel] raises the color's
 * opacity (the same APCA scrim math as every panel) until a white label clears over the photo
 * behind it, so it reads as a solid green/red surface — as solid as needed, no more.
 * Pass [brand] = null for a neutral glass surface (the engine's dark tint).
 */
@Composable
fun GlassActionSurface(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    brand: Color? = null,
    enabled: Boolean = true,
    cornerRadius: Dp = 14.dp,
    accents: List<Color> = listOf(Color.White),
    targetLc: Double = 60.0,
    onClickLabel: String? = null,
    content: @Composable BoxScope.() -> Unit,
) {
    val shape = RoundedCornerShape(cornerRadius)
    // Click handling sits on the panel itself, so the whole surface is the target whatever
    // size the caller gives it, and a wrap-content surface (a chip) stays as small as its label.
    val panelModifier = modifier
        .alpha(if (enabled) 1f else 0.4f)
        .clip(shape)
        .clickable(enabled = enabled, onClickLabel = onClickLabel, role = Role.Button, onClick = onClick)
    if (brand != null) {
        LegibleGlassPanel(accents = accents, scrimColor = brand, modifier = panelModifier, shape = shape, targetLc = targetLc) {
            Box(content = content)
        }
    } else {
        LegibleGlassPanel(accents = accents, modifier = panelModifier, shape = shape, targetLc = targetLc) {
            Box(content = content)
        }
    }
}

/** The text-label action button used by the run screen's action row (Stop / Resume / Reset / Start). */
@Composable
fun GlassActionButton(
    text: String,
    brand: Color,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    fontSize: TextUnit = 17.sp,
) {
    LegibleGlassPanel(
        accents = listOf(Color.White),
        scrimColor = brand,
        modifier = modifier.alpha(if (enabled) 1f else 0.4f),
        shape = RoundedCornerShape(14.dp),
        targetLc = 60.0,
        // Opacity is solved, not hand-set: the MAX of (white label clears APCA) and (the brand
        // surface stands out from the photo by GLASS_SURFACE_LC). Glassy where it can be, firm
        // where it must be — same model as every other glass surface.
    ) {
        Button(
            onClick = onClick,
            enabled = enabled,
            colors = ButtonDefaults.buttonColors(
                containerColor = Color.Transparent,
                contentColor = Color.White,
                disabledContainerColor = Color.Transparent,
                disabledContentColor = Color.White.copy(alpha = 0.6f),
            ),
            shape = RoundedCornerShape(14.dp),
            modifier = Modifier.fillMaxSize(),
        ) {
            Text(text, fontSize = fontSize, fontWeight = FontWeight.SemiBold) // legible-exempt: inside LegibleGlassPanel (white label solved)
        }
    }
}
