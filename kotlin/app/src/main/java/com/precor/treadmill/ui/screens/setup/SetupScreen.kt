package com.precor.treadmill.ui.screens.setup

import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.discovery.BleTreadmillDiscovery
import com.precor.treadmill.discovery.TreadmillDiscovery
import com.precor.treadmill.discovery.hasBleScanPermission
import com.precor.treadmill.discovery.mergeDiscoveredTreadmills
import com.precor.treadmill.discovery.requiredBleScanPermission
import com.precor.treadmill.ui.theme.LocalPrecorColors
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.koin.compose.koinInject

@Composable
fun SetupScreen(
    onConnected: () -> Unit,
    serverPreferences: ServerPreferences = koinInject(),
) {
    val colors = LocalPrecorColors.current
    val scope = rememberCoroutineScope()

    var url by remember { mutableStateOf("https://192.168.1.14:8000") }
    var userEditedUrl by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var connecting by remember { mutableStateOf(false) }

    // Run both passive BLE beacon discovery (Esp32Tap) and mDNS discovery (Pi),
    // merging and deduplicating by normalized baseUrl. Auto-connect on a single
    // result once BLE permission is resolved (unless the user is typing manually),
    // show picker on multiple, fall through to manual entry on zero.
    val context = LocalContext.current
    val mdnsDiscovery = remember { TreadmillDiscovery(context) }
    val bleDiscovery = remember { BleTreadmillDiscovery(context) }
    val mdnsFound by mdnsDiscovery.found.collectAsState()
    val bleFound by bleDiscovery.found.collectAsState()
    val found = remember(bleFound, mdnsFound) { mergeDiscoveredTreadmills(bleFound, mdnsFound) }

    var blePermissionGranted by remember { mutableStateOf(hasBleScanPermission(context)) }
    var blePermissionResolved by remember { mutableStateOf(blePermissionGranted) }
    var blePermissionRequested by remember { mutableStateOf(false) }
    val blePermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        blePermissionGranted = granted
        blePermissionResolved = true
    }

    var scanning by remember { mutableStateOf(true) }
    var hasAutoConnected by remember { mutableStateOf(false) }

    DisposableEffect(Unit) {
        mdnsDiscovery.start()
        onDispose {
            mdnsDiscovery.stop()
            bleDiscovery.stop()
        }
    }

    LaunchedEffect(Unit) {
        if (!blePermissionGranted && !blePermissionRequested) {
            blePermissionRequested = true
            blePermissionLauncher.launch(requiredBleScanPermission())
        }
    }

    // Single coherent scan window starting once BLE permission is resolved,
    // dispatching Binder scan registration off the main thread.
    LaunchedEffect(blePermissionResolved) {
        if (!blePermissionResolved) return@LaunchedEffect
        scanning = true
        if (blePermissionGranted) {
            withContext(Dispatchers.IO) { bleDiscovery.start() }
        }
        delay(4000)
        scanning = false
        withContext(Dispatchers.IO) { bleDiscovery.stop(clearResults = false) }
        mdnsDiscovery.stop(clearResults = false)
    }

    LaunchedEffect(found, blePermissionResolved, userEditedUrl, connecting) {
        if (found.size == 1 && !hasAutoConnected && !connecting && !userEditedUrl && blePermissionResolved) {
            hasAutoConnected = true
            serverPreferences.setServerUrl(found.first().baseUrl.trimEnd('/'))
            mdnsDiscovery.stop()
            withContext(Dispatchers.IO) { bleDiscovery.stop() }
            onConnected()
        }
    }

    fun connect() {
        val trimmed = url.trim()
        if (trimmed.isBlank()) {
            error = "Please enter a server URL"
            return
        }
        if (!trimmed.startsWith("http://") && !trimmed.startsWith("https://")) {
            error = "URL must start with http:// or https://"
            return
        }
        error = null
        connecting = true
        scope.launch {
            mdnsDiscovery.stop()
            withContext(Dispatchers.IO) { bleDiscovery.stop() }
            serverPreferences.setServerUrl(trimmed.trimEnd('/'))
            onConnected()
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(colors.bg)
            .systemBarsPadding(),
        contentAlignment = Alignment.Center,
    ) {
        Card(
            modifier = Modifier
                .widthIn(max = 400.dp)
                .padding(24.dp),
            colors = CardDefaults.cardColors(
                containerColor = colors.card,
            ),
            shape = MaterialTheme.shapes.large,
        ) {
            Column(
                modifier = Modifier.padding(24.dp),
                verticalArrangement = Arrangement.spacedBy(20.dp),
            ) {
                Text(
                    text = "Treddy",
                    style = MaterialTheme.typography.headlineMedium,
                    color = colors.text,
                )

                Text(
                    text = "Enter the server address to connect.",
                    style = MaterialTheme.typography.bodyMedium,
                    color = colors.text2,
                )

                if (found.size > 1) {
                    Text(
                        text = "Select your treadmill",
                        style = MaterialTheme.typography.bodyMedium,
                        color = colors.text2,
                    )
                    found.forEach { d ->
                        Button(
                            onClick = {
                                scope.launch {
                                    hasAutoConnected = true
                                    serverPreferences.setServerUrl(d.baseUrl.trimEnd('/'))
                                    mdnsDiscovery.stop()
                                    withContext(Dispatchers.IO) { bleDiscovery.stop() }
                                    onConnected()
                                }
                            },
                            modifier = Modifier.fillMaxWidth(),
                            colors = ButtonDefaults.buttonColors(
                                containerColor = colors.green,
                                contentColor = colors.bg,
                            ),
                            shape = MaterialTheme.shapes.medium,
                        ) { Text("${d.name}  —  ${d.baseUrl}") }
                    }
                    Text(
                        text = "— or enter manually —",
                        style = MaterialTheme.typography.bodySmall,
                        color = colors.text3,
                    )
                } else if (scanning && found.isEmpty()) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(18.dp),
                            strokeWidth = 2.dp,
                            color = colors.green,
                        )
                        Spacer(Modifier.width(8.dp))
                        Text(
                            text = "Looking for your treadmill…",
                            style = MaterialTheme.typography.bodyMedium,
                            color = colors.text2,
                        )
                    }
                }

                OutlinedTextField(
                    value = url,
                    onValueChange = {
                        url = it
                        userEditedUrl = true
                        error = null
                    },
                    modifier = Modifier.fillMaxWidth(),
                    label = { Text("Server URL") },
                    placeholder = { Text("https://rpi:8000") },
                    singleLine = true,
                    isError = error != null,
                    supportingText = error?.let { msg ->
                        { Text(msg) }
                    },
                    keyboardOptions = KeyboardOptions(
                        keyboardType = KeyboardType.Uri,
                        imeAction = ImeAction.Go,
                    ),
                    keyboardActions = KeyboardActions(
                        onGo = { connect() },
                    ),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedBorderColor = colors.green,
                        unfocusedBorderColor = colors.separator,
                        cursorColor = colors.green,
                        focusedLabelColor = colors.green,
                        unfocusedLabelColor = colors.text3,
                        focusedTextColor = colors.text,
                        unfocusedTextColor = colors.text,
                        errorBorderColor = colors.red,
                        focusedPlaceholderColor = colors.text4,
                        unfocusedPlaceholderColor = colors.text4,
                    ),
                )

                Button(
                    onClick = { connect() },
                    modifier = Modifier.fillMaxWidth(),
                    enabled = !connecting,
                    colors = ButtonDefaults.buttonColors(
                        containerColor = colors.green,
                        contentColor = colors.bg,
                        disabledContainerColor = colors.fill,
                        disabledContentColor = colors.text3,
                    ),
                    shape = MaterialTheme.shapes.medium,
                ) {
                    if (connecting) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(20.dp),
                            strokeWidth = 2.dp,
                            color = colors.bg,
                        )
                    } else {
                        Text(
                            text = "Connect",
                            style = MaterialTheme.typography.labelLarge,
                        )
                    }
                }
            }
        }
    }
}
