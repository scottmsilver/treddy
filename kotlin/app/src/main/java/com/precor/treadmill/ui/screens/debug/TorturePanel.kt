package com.precor.treadmill.ui.screens.debug

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableDoubleStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.torture.BeltGuard
import com.precor.treadmill.torture.RunState
import com.precor.treadmill.torture.StepResult
import com.precor.treadmill.torture.StepState
import com.precor.treadmill.torture.Suite
import com.precor.treadmill.torture.TortureRunner
import com.precor.treadmill.torture.Verdict
import com.precor.treadmill.ui.theme.LocalPrecorColors

private val MPH_CHOICES = listOf(1.0, 1.5, 2.0)
private val SOAK_CHOICES = listOf(10, 45, 60)
private val SUITES = listOf(
    Suite.QUICK to "Quick (no belt)",
    Suite.BELT to "Belt",
    Suite.SOAK to "Soak",
    Suite.WALKAWAY to "Walk-away (no belt)",
)

/**
 * Debug Console → TORTURE: pick a suite and read the results. While a run is live its controls
 * (Stop, "belt is clear", Done) are on the [TortureStrip], over every screen, and only there.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun TorturePanel(runner: TortureRunner, safetyBusy: Boolean) {
    val colors = LocalPrecorColors.current
    val state by runner.state.collectAsState()
    var mph by remember { mutableDoubleStateOf(BeltGuard.DEFAULT_MPH) }
    var soakMin by remember { mutableIntStateOf(45) }
    val canStart = !state.running && !safetyBusy

    Column(
        modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 12.dp, vertical = 10.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
            Text("Torture test", color = colors.text, fontSize = 16.sp, fontWeight = FontWeight.SemiBold)
            state.verdict?.takeIf { !state.running }?.let { VerdictPill(it) }
        }
        Text(
            "Runs the app's real link code against the board. Quick and Walk-away never move the belt. Belt and " +
                "Soak move an EMPTY belt and wait for your \"belt is clear\" tap. Stay nearby: the console's stop always works.",
            color = colors.text2, fontSize = 13.sp, lineHeight = 18.sp,
        )
        if (safetyBusy) Text("The SAFETY tab's check is running: wait for it to finish.", color = colors.yellow, fontSize = 13.sp)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("Belt mph:", color = colors.text2, fontSize = 13.sp, modifier = Modifier.align(Alignment.CenterVertically))
            MPH_CHOICES.forEach { v -> Chip("$v", mph == v, enabled = canStart) { mph = v } }
            Text("Soak min:", color = colors.text2, fontSize = 13.sp, modifier = Modifier.align(Alignment.CenterVertically))
            SOAK_CHOICES.forEach { v -> Chip("$v", soakMin == v, enabled = canStart) { soakMin = v } }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            SUITES.forEach { (suite, label) ->
                Button(
                    onClick = { runner.start(suite, mph, soakMin) },
                    enabled = canStart,
                    modifier = Modifier.heightIn(min = 48.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = colors.teal, contentColor = colors.bg),
                ) { Text(label, fontSize = 14.sp, fontWeight = FontWeight.SemiBold) }
            }
        }
        if (state.running) Text("Running: Stop and the other controls are in the bar at the top.", color = colors.text2, fontSize = 13.sp)
        if (state.running || state.steps.isNotEmpty() || state.notes.isNotEmpty() || state.reportPath != null) {
            Column(
                Modifier.fillMaxWidth().background(colors.card, RoundedCornerShape(8.dp)).padding(12.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Text(headline(state), color = colors.text2, fontSize = 12.sp, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.SemiBold)
                state.steps.forEach { step -> key(step.id) { StepRow(step) } }
                state.notes.forEach { Text(it, color = colors.yellow, fontSize = 13.sp) }
                state.reportPath?.let { SelectionContainer { Text("Report: $it", color = colors.text2, fontSize = 12.sp, fontFamily = FontFamily.Monospace) } }
            }
        }
    }
}

private fun headline(s: RunState): String =
    listOfNotNull(
        s.suite?.name,
        s.current.takeIf { s.running && it.isNotBlank() },
        "keep-alive gaps ${s.gapsSoFar}".takeIf { s.running },
    ).joinToString(" · ")

/**
 * Over every screen while a run is live: what it is doing, its Stop, the "belt is clear" tap and
 * guided prompts. At the top, so it never hides the Run screen's own Stop, and it takes every
 * touch that lands on it.
 */
@Composable
fun TortureStrip(runner: TortureRunner, modifier: Modifier = Modifier) {
    val colors = LocalPrecorColors.current
    val state by runner.state.collectAsState()
    val awaiting by runner.belt.awaitingConfirm.collectAsState()
    if (!state.running) return
    Box(modifier.fillMaxWidth().statusBarsPadding().padding(horizontal = 12.dp, vertical = 8.dp), contentAlignment = Alignment.TopCenter) {
        Surface(
            modifier = Modifier.widthIn(max = 760.dp),
            shape = RoundedCornerShape(12.dp),
            color = colors.card.copy(alpha = 0.96f),
        ) {
            Column(Modifier.padding(10.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text(
                        "TORTURE " + headline(state).ifEmpty { "…" },
                        color = colors.text, fontSize = 14.sp, fontFamily = FontFamily.Monospace, modifier = Modifier.weight(1f),
                    )
                    Button(
                        onClick = { runner.cancel() },
                        enabled = !state.stopping,
                        modifier = Modifier.heightIn(min = 56.dp).widthIn(min = 132.dp),
                        colors = ButtonDefaults.buttonColors(containerColor = colors.red, contentColor = colors.text),
                    ) { Text(if (state.stopping) "Stopping…" else "STOP", fontSize = 16.sp, fontWeight = FontWeight.Bold) }
                }
                if (awaiting && !state.stopping) ConfirmCard(runner, state)
                state.prompt?.takeIf { !state.stopping }?.let { PromptCard(it) { runner.answer() } }
            }
        }
    }
}

@Composable
private fun ConfirmCard(runner: TortureRunner, state: RunState) {
    val colors = LocalPrecorColors.current
    // The Belt suite's first step is the app's own safety check, which runs at up to 1.5 mph.
    val top = if (state.suite == Suite.BELT) maxOf(state.mph, BeltGuard.DEFAULT_MPH) else state.mph
    Surface(
        shape = RoundedCornerShape(8.dp),
        color = colors.elevated,
        border = BorderStroke(2.dp, colors.yellow),
    ) {
        Column(Modifier.fillMaxWidth().padding(12.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("⚠ The ${state.suite?.name ?: ""} test will move the belt", color = colors.yellow, fontSize = 15.sp, fontWeight = FontWeight.Bold)
            Text("Empty belt, up to $top mph. Make sure no one and nothing is on it.", color = colors.text, fontSize = 14.sp)
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                Button(
                    onClick = { runner.belt.confirmClear() },
                    modifier = Modifier.heightIn(min = 52.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = colors.yellow, contentColor = colors.bg),
                ) { Text("Belt is clear: move it", fontSize = 15.sp, fontWeight = FontWeight.Bold) }
                OutlinedButton(onClick = { runner.cancel() }, modifier = Modifier.heightIn(min = 52.dp)) {
                    Text("Cancel", color = colors.text, fontSize = 15.sp)
                }
            }
        }
    }
}

@Composable
private fun PromptCard(text: String, onDone: () -> Unit) {
    val colors = LocalPrecorColors.current
    Row(
        Modifier.fillMaxWidth().background(colors.elevated, RoundedCornerShape(8.dp)).padding(12.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(text, color = colors.text, fontSize = 15.sp, modifier = Modifier.weight(1f))
        Button(
            onClick = onDone,
            modifier = Modifier.heightIn(min = 52.dp),
            colors = ButtonDefaults.buttonColors(containerColor = colors.teal, contentColor = colors.bg),
        ) { Text("Done", fontSize = 15.sp) }
    }
}

@Composable
private fun Chip(label: String, selected: Boolean, enabled: Boolean, onClick: () -> Unit) {
    val colors = LocalPrecorColors.current
    Button(
        onClick = onClick, enabled = enabled,
        modifier = Modifier.heightIn(min = 48.dp),
        colors = ButtonDefaults.buttonColors(
            containerColor = if (selected) colors.blue else colors.elevated,
            contentColor = if (selected) colors.bg else colors.text,
        ),
    ) { Text(label, fontSize = 14.sp) }
}

@Composable
private fun VerdictPill(v: Verdict) {
    val colors = LocalPrecorColors.current
    val (bg, fg) = when (v) {
        Verdict.PASS -> colors.green to colors.bg
        Verdict.FAIL -> colors.red to colors.text
        Verdict.INCOMPLETE -> colors.elevated to colors.text
    }
    Text(v.name, color = fg, fontSize = 12.sp, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold,
        modifier = Modifier.background(bg, RoundedCornerShape(4.dp)).padding(horizontal = 10.dp, vertical = 3.dp))
}

@Composable
private fun StepRow(step: StepResult) {
    val colors = LocalPrecorColors.current
    val (label, bg, fg) = when (step.state) {
        StepState.PASS -> Triple("PASS", colors.green, colors.bg)
        StepState.FAIL -> Triple("FAIL", colors.red, colors.text)
        StepState.SKIP -> Triple("SKIP", colors.elevated, colors.text2)
        StepState.RUNNING -> Triple("RUN", colors.blue, colors.bg)
        StepState.PENDING -> Triple("WAIT", colors.elevated, colors.text3)
    }
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        Text(label, color = fg, fontSize = 12.sp, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold,
            textAlign = TextAlign.Center,
            modifier = Modifier.widthIn(min = 52.dp).background(bg, RoundedCornerShape(4.dp)).padding(horizontal = 6.dp, vertical = 3.dp))
        Column(Modifier.weight(1f)) {
            Text(step.name, color = colors.text, fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
            if (step.summary.isNotEmpty()) Text(step.summary, color = colors.text2, fontSize = 13.sp)
            if (step.numbers.isNotEmpty()) {
                Text(step.numbers.entries.joinToString("  ") { "${it.key}=${number(it.value)}" },
                    color = colors.text2, fontSize = 12.sp, fontFamily = FontFamily.Monospace)
            }
        }
    }
}

private fun number(v: Double): String = when {
    !v.isFinite() -> v.toString()
    v % 1.0 == 0.0 -> v.toLong().toString()
    else -> "%.2f".format(v)
}
