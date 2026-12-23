package com.precor.treadmill.ui.screens.household

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.data.sync.SyncEngine
import com.precor.treadmill.data.sync.SyncEvent
import com.precor.treadmill.data.sync.SyncStatus
import com.precor.treadmill.ui.components.SettingsRow
import com.precor.treadmill.ui.theme.LocalPrecorColors
import org.koin.compose.koinInject

/** Shown where a person is added on a household treadmill: they have no phone to read it on. */
const val WHO_CAN_SEE =
    "Runs on this treadmill go online. The household's managers, and whoever runs the server, can see them."

/** What to say under a new person's name; null off a household. */
@Composable
fun householdNote(engine: SyncEngine = koinInject()): String? {
    val status by engine.status.onMain()
    val member = when (val s = status) {
        is SyncStatus.UpToDate, is SyncStatus.Waiting -> true
        is SyncStatus.Pairing -> s.linking
        else -> false
    }
    return WHO_CAN_SEE.takeIf { member }
}

private enum class Ask { NAME, LEAVE }

/** Settings, "Household". [person] is who is using the treadmill, null for a guest. */
@Composable
fun HouseholdSection(
    person: Profile?,
    engine: SyncEngine = koinInject(),
    store: LocalTreadmillStore = koinInject(),
) {
    val status by engine.status.onMain()
    if (status == SyncStatus.Off) return
    val colors = LocalPrecorColors.current
    val event by engine.event.onMain()
    val linked by engine.linked.onMain()
    val leftOut by engine.leftOut.onMain()
    val live by store.sessionLive.onMain()
    var ask by remember { mutableStateOf<Ask?>(null) }
    /** The open code dialog: true when it is for linking a phone. */
    var code by remember { mutableStateOf<Boolean?>(null) }
    var name by remember { mutableStateOf("Treadmill") }

    fun add() {
        engine.addTreadmill(name)
        code = false
    }
    fun link() {
        engine.linkPhone(person?.id ?: return)
        code = true
    }

    Column(Modifier.fillMaxWidth()) {
        Text(
            text = "HOUSEHOLD",
            color = colors.text3,
            fontSize = 13.sp,
            fontWeight = FontWeight.SemiBold,
            letterSpacing = 0.3.sp,
            modifier = Modifier.padding(top = 20.dp, bottom = 8.dp),
        )
        when (val s = status) {
            SyncStatus.NotAdded -> {
                Line("See everyone's runs online")
                SettingsRow("Add to a household", enabled = !live) { ask = Ask.NAME }
            }
            is SyncStatus.UpToDate -> Member(
                s.household,
                if (person?.id in leftOut) "Your runs aren't sent online" else "All runs are online",
            )
            is SyncStatus.Waiting -> Member(
                s.household,
                listOf(if (s.runs == 1) "1 run waiting" else "${s.runs} runs waiting", s.reason)
                    .filter { it.isNotBlank() }.joinToString(" · "),
            )
            is SyncStatus.Pairing -> {
                Line("Waiting for your phone")
                SettingsRow("Show code", enabled = !live) { code = s.linking }
            }
            SyncStatus.Removed -> {
                Line("This treadmill was taken out of the household. Everything is still on this tablet.")
                SettingsRow("Add again", enabled = !live) { ask = Ask.NAME }
            }
            SyncStatus.Off -> Unit
        }
        if (status is SyncStatus.UpToDate || status is SyncStatus.Waiting) {
            when (person?.id) {
                null -> Unit
                in linked -> Line("Your phone is linked")
                else -> {
                    if (person?.id in leftOut) Line("To send your runs online, link your phone.")
                    SettingsRow("Link my phone", enabled = !live) { link() }
                }
            }
            SettingsRow("Leave household", enabled = !live) { ask = Ask.LEAVE }
        }
        if (live) Line("Changes wait until this workout ends.")
        (event as? SyncEvent.Failed)?.let {
            if (code == null) Text("Didn't work: ${it.reason}", color = colors.red, fontSize = 13.sp, modifier = Modifier.padding(4.dp))
        }
        Spacer(Modifier.height(8.dp))
        HorizontalDivider(color = colors.separator, thickness = 0.5.dp)
    }

    when (ask) {
        Ask.NAME -> AlertDialog(
            onDismissRequest = { ask = null },
            containerColor = colors.card,
            titleContentColor = colors.text,
            textContentColor = colors.text2,
            title = { Text("Name this treadmill", fontWeight = FontWeight.Bold) },
            text = {
                OutlinedTextField(
                    value = name,
                    onValueChange = { name = it.take(40) },
                    modifier = Modifier.fillMaxWidth(),
                    label = { Text("Treadmill name") },
                    singleLine = true,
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
            },
            confirmButton = {
                TextButton(onClick = { ask = null; add() }, enabled = name.isNotBlank() && !live) {
                    Text("Continue", color = if (name.isNotBlank()) colors.green else colors.text4)
                }
            },
            dismissButton = { TextButton(onClick = { ask = null }) { Text("Cancel", color = colors.text3) } },
        )
        Ask.LEAVE -> AlertDialog(
            onDismissRequest = { ask = null },
            containerColor = colors.card,
            titleContentColor = colors.text,
            textContentColor = colors.text2,
            title = { Text("Leave the household?", fontWeight = FontWeight.Bold) },
            text = { Text("Runs stop going online. Everything stays on this tablet.") },
            confirmButton = { TextButton(onClick = { ask = null; engine.leave() }) { Text("Leave", color = colors.red) } },
            dismissButton = { TextButton(onClick = { ask = null }) { Text("Cancel", color = colors.text3) } },
        )
        null -> Unit
    }

    code?.let { linking ->
        PairingDialog(linking = linking, onNewCode = { if (linking) link() else add() }, onClose = { code = null })
    }
}

@Composable
private fun Member(household: String, state: String) {
    val colors = LocalPrecorColors.current
    Text(
        text = buildAnnotatedString {
            if (household.isNotBlank()) {
                withStyle(SpanStyle(color = colors.text, fontWeight = FontWeight.Bold)) { append(household) }
                append(" · ")
            }
            append(state)
        },
        color = colors.text2,
        fontSize = 15.sp,
        modifier = Modifier.padding(horizontal = 4.dp, vertical = 8.dp),
    )
}

@Composable
private fun Line(text: String) {
    Text(
        text = text,
        color = LocalPrecorColors.current.text2,
        fontSize = 15.sp,
        modifier = Modifier.padding(horizontal = 4.dp, vertical = 8.dp),
    )
}
