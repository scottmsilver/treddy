package com.precor.treadmill.ui.components

import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.theme.legibleOn
import com.precor.treadmill.ui.theme.PillShape

@Composable
fun VoiceOverlay(
    voiceState: String, // "idle", "listening", "processing", "speaking"
    modifier: Modifier = Modifier,
) {
    val colors = LocalPrecorColors.current
    val active = voiceState == "listening" || voiceState == "processing" || voiceState == "speaking"
    val isListening = voiceState == "listening"
    val isProcessing = voiceState == "processing"

    AnimatedVisibility(
        visible = active,
        enter = slideInVertically(initialOffsetY = { -it }) + fadeIn(),
        exit = slideOutVertically(targetOffsetY = { -it }) + fadeOut(),
        modifier = modifier
            .fillMaxWidth()
            .statusBarsPadding(),
    ) {
        Box(
            modifier = Modifier.fillMaxWidth(),
            contentAlignment = Alignment.TopCenter,
        ) {
            // App-level overlay: no photo sampler here, so make the pill its own SOLID-enough
            // surface (so whatever's behind doesn't bleed through) and run the label through the
            // legibility guard against that surface (fixes the old red-on-red translucent pill).
            val pillColor = when {
                isListening -> colors.red
                isProcessing -> VoiceThinkingAmber
                else -> colors.purple
            }
            val pillBg = pillColor.copy(alpha = 0.9f)
            Row(
                modifier = Modifier
                    .padding(top = 8.dp)
                    .background(color = pillBg, shape = PillShape)
                    .padding(horizontal = 16.dp, vertical = 6.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                if (isListening || isProcessing) {
                    val infiniteTransition = rememberInfiniteTransition(label = "voicePulse")
                    val pulseAlpha by infiniteTransition.animateFloat(
                        initialValue = 1f,
                        targetValue = 0.3f,
                        animationSpec = infiniteRepeatable(
                            animation = tween(if (isProcessing) 900 else 1200, easing = EaseInOut),
                            repeatMode = RepeatMode.Reverse,
                        ),
                        label = "pulseAlpha",
                    )
                    Box(
                        modifier = Modifier
                            .size(8.dp)
                            .alpha(pulseAlpha)
                            .clip(CircleShape)
                            .background(Color.White.legibleOn(pillColor)),
                    )
                }
                Text(
                    text = when {
                        isListening -> "Listening..."
                        isProcessing -> "Thinking..."
                        else -> "Speaking..."
                    },
                    color = Color.White.legibleOn(pillColor),
                    fontSize = 13.sp,
                    fontWeight = FontWeight.Medium,
                )
            }
        }
    }
}
