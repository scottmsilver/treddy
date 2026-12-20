package com.precor.treadmill.ui.screens.debug

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.ble.BleSafetyDiagnosticRunner
import com.precor.treadmill.ble.LatencySummary
import com.precor.treadmill.ble.SafetyCheckResult
import com.precor.treadmill.ble.SafetySuiteStatus
import com.precor.treadmill.ble.SafetySuiteUiState
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.viewmodel.KVEntry
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import kotlinx.coroutines.launch
import org.koin.compose.koinInject
import org.koin.androidx.compose.koinViewModel

private enum class DebugTab { STREAM, LOG, SAFETY, TORTURE }

@Composable
fun DebugScreen(
    viewModel: TreadmillViewModel = koinViewModel(),
    api: TreadmillApi = koinInject(),
    safetyRunner: BleSafetyDiagnosticRunner = koinInject(),
    tortureRunner: com.precor.treadmill.torture.TortureRunner = koinInject(),
) {
    val colors = LocalPrecorColors.current
    val status by viewModel.status.collectAsState()
    val kvLog by viewModel.kvLog.collectAsState()

    var tab by remember { mutableStateOf(DebugTab.STREAM) }
    val context = androidx.compose.ui.platform.LocalContext.current
    val debuggable = (context.applicationInfo.flags and android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0
    val tabs = DebugTab.entries.filter { it != DebugTab.TORTURE || debuggable }
    val tortureState by tortureRunner.state.collectAsState()
    val safetyState by safetyRunner.uiState.collectAsState()

    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(colors.bg)
            .statusBarsPadding(),
    ) {
        // Motor cache
        MotorCache(motor = status.motor)

        // Tab bar
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .height(44.dp),
        ) {
            tabs.forEach { t ->
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxHeight()
                        .clickable { tab = t },
                    contentAlignment = Alignment.Center,
                ) {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Spacer(Modifier.weight(1f))
                        Text(
                            text = t.name,
                            color = if (tab == t) colors.text else colors.text4,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                            fontWeight = FontWeight.SemiBold,
                            letterSpacing = 0.5.sp,
                        )
                        Spacer(Modifier.weight(1f))
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(2.dp)
                                .background(
                                    if (tab == t) colors.teal else colors.bg
                                ),
                        )
                    }
                }
            }
        }

        HorizontalDivider(color = colors.fill2, thickness = 1.dp)

        // Tab content
        when (tab) {
            DebugTab.STREAM -> KVStream(kvLog = kvLog)
            DebugTab.LOG -> LogViewer(api = api)
            DebugTab.SAFETY -> SafetyCheckPanel(safetyRunner = safetyRunner, tortureBusy = tortureState.running)
            DebugTab.TORTURE -> TorturePanel(runner = tortureRunner, safetyBusy = safetyState.status == SafetySuiteStatus.RUNNING)
        }
    }
}

@Composable
private fun MotorCache(motor: Map<String, String>) {
    val colors = LocalPrecorColors.current
    val keys = motor.keys.sorted()

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 8.dp)
            .padding(top = 8.dp, bottom = 6.dp),
    ) {
        Text(
            text = "MOTOR LAST VALUES",
            color = colors.orange,
            fontSize = 10.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.SemiBold,
            modifier = Modifier.padding(bottom = 4.dp),
        )

        if (keys.isEmpty()) {
            Text(
                text = "Waiting...",
                color = colors.text4,
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
            )
        } else {
            // Flow layout approximation with wrapping Row
            @OptIn(ExperimentalLayoutApi::class)
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(10.dp),
                verticalArrangement = Arrangement.spacedBy(2.dp),
            ) {
                keys.forEach { key ->
                    Row {
                        Text(
                            text = "$key:",
                            color = colors.text4,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                            maxLines = 1,
                        )
                        Text(
                            text = motor[key] ?: "",
                            color = colors.orange,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                            maxLines = 1,
                        )
                    }
                }
            }
        }
    }

    HorizontalDivider(color = colors.fill2, thickness = 2.dp)
}

@Composable
private fun KVStream(kvLog: List<KVEntry>) {
    val colors = LocalPrecorColors.current
    val listState = rememberLazyListState()

    // Auto-scroll to bottom when near bottom
    LaunchedEffect(kvLog.size) {
        val info = listState.layoutInfo
        val lastVisible = info.visibleItemsInfo.lastOrNull()?.index ?: 0
        val totalItems = info.totalItemsCount
        if (totalItems == 0 || totalItems - lastVisible < 5) {
            listState.animateScrollToItem(maxOf(0, kvLog.size - 1))
        }
    }

    LazyColumn(
        state = listState,
        modifier = Modifier.fillMaxSize(),
    ) {
        items(kvLog, key = { "${it.ts}-${it.src}-${it.key}-${it.value}" }) { entry ->
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 8.dp, vertical = 0.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                // Timestamp
                Text(
                    text = entry.ts,
                    color = colors.text4,
                    fontSize = 10.sp,
                    fontFamily = FontFamily.Monospace,
                    maxLines = 1,
                    modifier = Modifier.width(68.dp),
                )
                // Direction arrow
                Text(
                    text = if (entry.src == "motor") "\u25C2" else "\u25B8",
                    color = if (entry.src == "motor") colors.orange else colors.teal,
                    fontSize = 9.sp,
                    fontFamily = FontFamily.Monospace,
                    maxLines = 1,
                    modifier = Modifier.width(12.dp),
                )
                // Key
                Text(
                    text = entry.key,
                    color = colors.text3,
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                    maxLines = 1,
                    modifier = Modifier.width(42.dp),
                )
                // Value
                Text(
                    text = entry.value,
                    color = if (entry.src == "motor") colors.orange else colors.teal,
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                    maxLines = 1,
                )
            }
        }
    }
}

@Composable
private fun LogViewer(api: TreadmillApi) {
    val colors = LocalPrecorColors.current
    val scope = rememberCoroutineScope()
    var lines by remember { mutableStateOf<List<String>>(emptyList()) }
    var loading by remember { mutableStateOf(false) }

    fun fetchLog() {
        loading = true
        scope.launch {
            runCatching {
                val res = api.getLog(200)
                lines = res.lines
            }.onFailure {
                lines = listOf("(failed to fetch log)")
            }
            loading = false
        }
    }

    LaunchedEffect(Unit) { fetchLog() }

    Column(modifier = Modifier.fillMaxSize()) {
        // Toolbar
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 8.dp, vertical = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Button(
                onClick = { fetchLog() },
                enabled = !loading,
                colors = ButtonDefaults.buttonColors(
                    containerColor = colors.fill,
                    contentColor = colors.text2,
                ),
                contentPadding = PaddingValues(horizontal = 10.dp, vertical = 4.dp),
            ) {
                Text(
                    text = if (loading) "Loading..." else "Refresh",
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                )
            }
            Text(
                text = "${lines.size} lines",
                color = colors.text4,
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace,
            )
        }

        HorizontalDivider(color = colors.fill2, thickness = 1.dp)

        // Log content
        Column(
            modifier = Modifier
                .fillMaxSize()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 8.dp, vertical = 4.dp),
        ) {
            lines.forEach { line ->
                Text(
                    text = line,
                    color = colors.text2,
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                    lineHeight = 16.sp,
                )
            }
        }
    }
}

@Composable
private fun SafetyCheckPanel(safetyRunner: BleSafetyDiagnosticRunner, tortureBusy: Boolean) {
    val colors = LocalPrecorColors.current
    val scope = rememberCoroutineScope()
    val uiState by safetyRunner.uiState.collectAsState()
    var showBeltConfirmDialog by remember { mutableStateOf(false) }

    val isRunning = uiState.status == SafetySuiteStatus.RUNNING

    if (showBeltConfirmDialog) {
        AlertDialog(
            onDismissRequest = { showBeltConfirmDialog = false },
            containerColor = colors.card,
            titleContentColor = colors.text,
            textContentColor = colors.text2,
            title = {
                Text(
                    text = "Confirm Belt Is Clear",
                    fontWeight = FontWeight.SemiBold,
                    fontSize = 16.sp,
                )
            },
            text = {
                Text(
                    text = "This safety test will briefly move the treadmill belt at low speed (up to 1.5 mph) to verify interval changes, pause response, and emergency stop.\n\nPlease confirm that no one and nothing is on the belt before starting.",
                    fontSize = 13.sp,
                    lineHeight = 19.sp,
                )
            },
            confirmButton = {
                Button(
                    onClick = {
                        showBeltConfirmDialog = false
                        scope.launch { safetyRunner.runBeltSafetySuite(confirmedBeltClear = true) }
                    },
                    colors = ButtonDefaults.buttonColors(
                        containerColor = colors.green,
                        contentColor = colors.bg,
                    ),
                ) {
                    Text("Belt Is Clear — Start Test", fontWeight = FontWeight.SemiBold)
                }
            },
            dismissButton = {
                TextButton(onClick = { showBeltConfirmDialog = false }) {
                    Text("Cancel", color = colors.text2)
                }
            },
        )
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 12.dp, vertical = 10.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        // Section header
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(
                text = "BLE Safety & Latency Check",
                color = colors.text,
                fontSize = 15.sp,
                fontWeight = FontWeight.SemiBold,
            )
            SafetyStatusPill(status = uiState.status)
        }

        // Action buttons
        @OptIn(ExperimentalLayoutApi::class)
        FlowRow(
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Button(
                onClick = { scope.launch { safetyRunner.runNoBeltSuite() } },
                enabled = !isRunning && !tortureBusy,
                colors = ButtonDefaults.buttonColors(
                    containerColor = colors.teal,
                    contentColor = colors.bg,
                ),
            ) {
                Text(
                    text = "Run Radio Check (No Belt)",
                    fontSize = 12.sp,
                    fontWeight = FontWeight.SemiBold,
                )
            }
            Button(
                onClick = { showBeltConfirmDialog = true },
                enabled = !isRunning && !tortureBusy,
                colors = ButtonDefaults.buttonColors(
                    containerColor = colors.elevated,
                    contentColor = colors.text,
                ),
            ) {
                Text(
                    text = "Run Belt Safety Test (<= 1.5 mph)",
                    fontSize = 12.sp,
                    fontWeight = FontWeight.SemiBold,
                )
            }
        }

        // Live progress / current step
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .background(colors.card, RoundedCornerShape(8.dp))
                .padding(10.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Text(
                text = uiState.currentStep,
                color = when (uiState.status) {
                    SafetySuiteStatus.COMPLETED -> colors.green
                    SafetySuiteStatus.FAILED -> colors.red
                    else -> colors.text
                },
                fontSize = 12.sp,
                fontFamily = FontFamily.Monospace,
                fontWeight = FontWeight.Medium,
            )
            if (isRunning) {
                LinearProgressIndicator(
                    modifier = Modifier.fillMaxWidth(),
                    color = colors.teal,
                    trackColor = colors.fill2,
                )
            }
        }

        // Latency summary
        uiState.latencySummary?.let { summary ->
            LatencySummaryCard(summary = summary)
        }

        // Per-step PASS/FAIL results
        if (uiState.checks.isNotEmpty()) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(colors.card, RoundedCornerShape(8.dp))
                    .padding(10.dp),
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                Text(
                    text = "CHECK RESULTS",
                    color = colors.text3,
                    fontSize = 10.sp,
                    fontFamily = FontFamily.Monospace,
                    fontWeight = FontWeight.SemiBold,
                )
                uiState.checks.forEach { check ->
                    SafetyCheckRow(check = check)
                }
            }
        }

        // Server safety + FlightRing tail
        if (uiState.serverSafety.isNotEmpty() || uiState.flightRingTail.isNotEmpty()) {
            ServerDiagnosticsCard(uiState = uiState)
        }
    }
}

@Composable
private fun SafetyStatusPill(status: SafetySuiteStatus) {
    val colors = LocalPrecorColors.current
    val (label, bg, fg) = when (status) {
        SafetySuiteStatus.IDLE -> Triple("IDLE", colors.fill, colors.text2)
        SafetySuiteStatus.RUNNING -> Triple("RUNNING", colors.blue, colors.bg)
        SafetySuiteStatus.COMPLETED -> Triple("PASS", colors.green, colors.bg)
        SafetySuiteStatus.FAILED -> Triple("FAIL", colors.red, colors.text)
    }
    Box(
        modifier = Modifier
            .background(bg, RoundedCornerShape(4.dp))
            .padding(horizontal = 8.dp, vertical = 2.dp),
    ) {
        Text(
            text = label,
            color = fg,
            fontSize = 10.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.Bold,
        )
    }
}

@Composable
private fun LatencySummaryCard(summary: LatencySummary) {
    val colors = LocalPrecorColors.current
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .background(colors.card, RoundedCornerShape(8.dp))
            .padding(10.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(
            text = "REACTION LATENCY (${summary.sampleCount} samples)",
            color = colors.text3,
            fontSize = 10.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.SemiBold,
        )
        Text(
            text = "p50: ${summary.p50Ms} ms   p95: ${summary.p95Ms} ms   max: ${summary.maxMs} ms",
            color = colors.teal,
            fontSize = 12.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.SemiBold,
        )
        val extras = buildList {
            summary.preemptMs?.let { add("preempt=${it}ms") }
            summary.startToEmulateMs?.let { add("start->emu=${it}ms") }
            summary.pauseAttMs?.let { add("pause_att=${it}ms") }
            summary.pauseNotifyMs?.let { add("pause_notify=${it}ms") }
            summary.estopUnderBulkMs?.let { add("estop_bulk=${it}ms") }
        }
        if (extras.isNotEmpty()) {
            Text(
                text = extras.joinToString("  •  "),
                color = colors.text2,
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
            )
        }
    }
}

@Composable
private fun SafetyCheckRow(check: SafetyCheckResult) {
    val colors = LocalPrecorColors.current
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.Top,
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Box(
            modifier = Modifier
                .background(
                    if (check.passed) colors.green else colors.red,
                    RoundedCornerShape(4.dp),
                )
                .padding(horizontal = 6.dp, vertical = 2.dp),
        ) {
            Text(
                text = if (check.passed) "PASS" else "FAIL",
                color = if (check.passed) colors.bg else colors.text,
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace,
                fontWeight = FontWeight.Bold,
            )
        }
        Column(modifier = Modifier.weight(1f)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Text(
                    text = check.name,
                    color = colors.text,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Medium,
                )
                Text(
                    text = "${check.durationMs} ms",
                    color = colors.text4,
                    fontSize = 10.sp,
                    fontFamily = FontFamily.Monospace,
                )
            }
            Text(
                text = check.detail,
                color = colors.text2,
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
            )
        }
    }
}

@Composable
private fun ServerDiagnosticsCard(uiState: SafetySuiteUiState) {
    val colors = LocalPrecorColors.current
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .background(colors.card, RoundedCornerShape(8.dp))
            .padding(10.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        if (uiState.serverSafety.isNotEmpty()) {
            Text(
                text = "SERVER SAFETY STATE",
                color = colors.text3,
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace,
                fontWeight = FontWeight.SemiBold,
            )
            @OptIn(ExperimentalLayoutApi::class)
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(10.dp),
                verticalArrangement = Arrangement.spacedBy(2.dp),
            ) {
                uiState.serverSafety.entries.sortedBy { it.key }.forEach { (k, v) ->
                    Text(
                        text = "$k=$v",
                        color = if (k == "fault" && v == "true") colors.red else colors.text2,
                        fontSize = 11.sp,
                        fontFamily = FontFamily.Monospace,
                    )
                }
            }
        }
        if (uiState.flightRingTail.isNotEmpty()) {
            Text(
                text = "SERVER FLIGHT RING TAIL",
                color = colors.text3,
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace,
                fontWeight = FontWeight.SemiBold,
            )
            uiState.flightRingTail.forEach { entry ->
                Text(
                    text = entry,
                    color = colors.text2,
                    fontSize = 10.sp,
                    fontFamily = FontFamily.Monospace,
                    lineHeight = 14.sp,
                )
            }
        }
    }
}
