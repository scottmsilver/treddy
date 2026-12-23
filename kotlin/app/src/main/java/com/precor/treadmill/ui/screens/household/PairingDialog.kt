package com.precor.treadmill.ui.screens.household

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.sync.SyncEngine
import com.precor.treadmill.data.sync.SyncEvent
import com.precor.treadmill.data.sync.SyncStatus
import com.precor.treadmill.ui.theme.LocalPrecorColors
import kotlin.math.floor
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.StateFlow
import org.koin.compose.koinInject

/**
 * The app collects on the main thread anyway. Compose's test rule would do it on the engine's
 * thread, and then a redraw is now and then lost.
 */
@Composable
internal fun <T> StateFlow<T>.onMain(): State<T> = collectAsState(Dispatchers.Main.immediate)

/**
 * The QR code a phone scans, to add the treadmill or to link a person ([linking]). Tapping
 * outside only hides it; Cancel gives the code up. It closes if a workout starts.
 */
@Composable
fun PairingDialog(
    linking: Boolean,
    onNewCode: () -> Unit,
    onClose: () -> Unit,
    engine: SyncEngine = koinInject(),
    store: LocalTreadmillStore = koinInject(),
) {
    val colors = LocalPrecorColors.current
    val status by engine.status.onMain()
    val event by engine.event.onMain()
    val live by store.sessionLive.onMain()
    LaunchedEffect(live) { if (live) onClose() }

    val code = status as? SyncStatus.Pairing
    val household = when (val s = status) {
        is SyncStatus.UpToDate -> s.household
        is SyncStatus.Waiting -> s.household
        else -> ""
    }
    val title = when {
        code != null -> "Scan with your phone"
        event == SyncEvent.Done && linking -> "Phone linked"
        event == SyncEvent.Done -> if (household.isBlank()) "Added" else "Added to $household"
        event == SyncEvent.Expired -> "That code ran out"
        event is SyncEvent.Failed -> "Couldn't get a code"
        else -> "Getting a code…"
    }

    AlertDialog(
        onDismissRequest = onClose,
        containerColor = colors.card,
        titleContentColor = colors.text,
        textContentColor = colors.text2,
        title = { Text(title, fontWeight = FontWeight.Bold) },
        text = {
            Column(
                modifier = Modifier.fillMaxWidth().verticalScroll(rememberScrollState()),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                when {
                    code != null -> {
                        QrCode(code.qr)
                        Text(code.code, color = colors.text, fontSize = 34.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
                        Text(code.url, fontSize = 14.sp, textAlign = TextAlign.Center)
                        Text(timeLeft(code.expiresAt), color = colors.text3, fontSize = 13.sp)
                    }
                    event is SyncEvent.Failed -> Text((event as SyncEvent.Failed).reason.replaceFirstChar { it.uppercase() })
                    event == SyncEvent.Done -> Text(
                        if (linking) "Those runs are yours online now." else "Everyone's runs will show up online by themselves.",
                    )
                    event == null -> CircularProgressIndicator(Modifier.size(28.dp), color = colors.green, strokeWidth = 3.dp)
                }
            }
        },
        confirmButton = {
            when {
                event == SyncEvent.Done && code == null -> TextButton(onClick = onClose) { Text("Done", color = colors.green) }
                (event == SyncEvent.Expired || event is SyncEvent.Failed) && code == null ->
                    TextButton(onClick = onNewCode) { Text("New code", color = colors.green) }
            }
        },
        dismissButton = {
            if (code != null || event != SyncEvent.Done) {
                TextButton(onClick = { engine.cancelPairing(); onClose() }) { Text("Cancel", color = colors.text3) }
            }
        },
    )
}

/** Dark modules on white, with the four-module quiet border readers need. */
@Composable
private fun QrCode(rows: List<String>) {
    Canvas(
        Modifier
            .size(264.dp)
            .clip(RoundedCornerShape(12.dp))
            .background(Color.White)
            .semantics { contentDescription = "QR code" },
    ) {
        if (rows.isEmpty()) return@Canvas
        // Whole pixels, so no hairlines show between neighbouring modules.
        val module = floor(size.width / (rows.size + 8))
        val margin = floor((size.width - module * rows.size) / 2)
        rows.forEachIndexed { y, row ->
            row.forEachIndexed { x, bit ->
                if (bit == '1') drawRect(Color.Black, Offset(margin + x * module, margin + y * module), Size(module, module))
            }
        }
    }
}

@Composable
private fun timeLeft(expiresAt: Long): String {
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    LaunchedEffect(Unit) {
        while (true) {
            delay(1_000)
            now = System.currentTimeMillis()
        }
    }
    val left = ((expiresAt - now) / 1_000).coerceAtLeast(0)
    return if (left == 0L) "Time is up" else "%d:%02d left".format(left / 60, left % 60)
}
