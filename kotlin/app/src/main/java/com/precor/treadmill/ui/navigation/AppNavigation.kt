package com.precor.treadmill.ui.navigation

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.net.Uri
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.EnterTransition
import androidx.compose.animation.ExitTransition
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.layout.Layout
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.core.content.ContextCompat
import androidx.core.app.ActivityCompat
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.ui.components.*
import com.precor.treadmill.ui.screens.debug.DebugScreen
import com.precor.treadmill.ui.screens.lobby.LobbyScreen
import com.precor.treadmill.ui.screens.profiles.ProfilePickerScreen
import com.precor.treadmill.ui.screens.running.RunningScreen
import com.precor.treadmill.ui.screens.setup.SetupScreen
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import kotlinx.coroutines.launch
import org.koin.compose.koinInject
import org.koin.androidx.compose.koinViewModel

object Routes {
    const val SETUP = "setup"
    const val PROFILES = "profiles"
    const val LOBBY = "lobby"
    const val RUNNING = "running"
    const val DEBUG = "debug"
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun AppNavigation(
    navController: NavHostController = rememberNavController(),
    serverPreferences: ServerPreferences = koinInject(),
    onVoiceInputDisabled: () -> Unit = {},
    onWakeWordScreenAllowed: (Boolean) -> Unit = {},
) {
    val colors = LocalPrecorColors.current
    val context = LocalContext.current
    val serverUrl by serverPreferences.serverUrl.collectAsState(initial = null)
    val viewModel: TreadmillViewModel = koinViewModel()
    val voiceViewModel: VoiceViewModel = koinViewModel()
    val wsConnected by viewModel.wsConnected.collectAsState()
    val scope = rememberCoroutineScope()
    val voiceInputPreference by produceState<Boolean?>(initialValue = null, serverPreferences) {
        serverPreferences.voiceInputEnabled.collect { value = it }
    }
    val voiceInputEnabled = voiceInputPreference == true
    val persistedMicrophonePermissionRequested by
        serverPreferences.microphonePermissionRequested.collectAsState(initial = false)

    LaunchedEffect(voiceInputPreference) {
        voiceInputPreference?.let { enabled ->
            voiceViewModel.setVoiceInputEnabled(enabled)
        }
    }

    // Runtime mic permission handling
    var pendingVoicePrompt by remember { mutableStateOf<String?>(null) }
    var activateVoiceAfterPermission by remember { mutableStateOf(false) }
    var microphonePermissionRequested by remember { mutableStateOf(false) }
    LaunchedEffect(persistedMicrophonePermissionRequested) {
        if (persistedMicrophonePermissionRequested) microphonePermissionRequested = true
    }
    var microphonePermissionGranted by remember {
        mutableStateOf(
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED,
        )
    }
    LifecycleResumeEffect(context) {
        val granted =
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED
        if (granted && !microphonePermissionGranted && activateVoiceAfterPermission) {
            voiceViewModel.toggle(pendingVoicePrompt)
            activateVoiceAfterPermission = false
            pendingVoicePrompt = null
        }
        microphonePermissionGranted = granted
        onPauseOrDispose { }
    }
    val micPermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        microphonePermissionGranted = granted
        if (granted && activateVoiceAfterPermission) {
            voiceViewModel.toggle(pendingVoicePrompt)
        }
        activateVoiceAfterPermission = false
        pendingVoicePrompt = null
    }

    val requestMicrophonePermission: (Boolean, String?) -> Unit = { activateVoice, prompt ->
        val activity = context as? Activity
        when (
            microphonePermissionAction(
                granted = microphonePermissionGranted,
                previouslyRequested = microphonePermissionRequested,
                shouldShowRationale = activity?.let {
                    ActivityCompat.shouldShowRequestPermissionRationale(
                        it,
                        Manifest.permission.RECORD_AUDIO,
                    )
                } ?: false,
            )
        ) {
            MicrophonePermissionAction.None -> {
                if (activateVoice) voiceViewModel.toggle(prompt)
            }
            MicrophonePermissionAction.RequestPermission -> {
                pendingVoicePrompt = prompt
                activateVoiceAfterPermission = activateVoice
                microphonePermissionRequested = true
                scope.launch { serverPreferences.setMicrophonePermissionRequested(true) }
                micPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
            }
            MicrophonePermissionAction.OpenAppSettings -> {
                pendingVoicePrompt = prompt
                activateVoiceAfterPermission = activateVoice
                context.startActivity(
                    Intent(
                        Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.parse("package:${context.packageName}"),
                    ),
                )
            }
        }
    }

    val handleVoiceToggle: (String?) -> Unit = handleVoiceToggle@{ prompt ->
        if (!voiceInputEnabled) return@handleVoiceToggle
        if (voiceViewModel.voiceState.value == VoiceState.IDLE) {
            if (microphonePermissionGranted) {
                voiceViewModel.toggle(prompt)
            } else {
                requestMicrophonePermission(true, prompt)
            }
        } else {
            voiceViewModel.toggle(prompt)
        }
    }

    // Voice state from ViewModel
    val voiceStateEnum by voiceViewModel.voiceState.collectAsState()

    // Drive always-on Gemini connection lifecycle from server WS state
    LaunchedEffect(wsConnected) {
        if (wsConnected) voiceViewModel.ensureConnected()
        else voiceViewModel.onServerDisconnected()
    }

    // Profile state for nav bar
    val activeProfile by viewModel.activeProfile.collectAsState()
    val guestMode by viewModel.guestMode.collectAsState()

    // Keep voice context updated with treadmill state, live session telemetry, and user weight
    val treadmillStatus by viewModel.status.collectAsState()
    val programState by viewModel.program.collectAsState()
    val sessionState by viewModel.session.collectAsState()
    LaunchedEffect(treadmillStatus, programState, sessionState, activeProfile) {
        // Build a StatusMessage from current state for voice context
        val statusMsg = com.precor.treadmill.data.remote.models.StatusMessage(
            proxy = treadmillStatus.proxy,
            emulate = treadmillStatus.emulate,
            emuSpeed = treadmillStatus.emuSpeed,
            emuSpeedMph = treadmillStatus.emuSpeed / 10.0,
            emuIncline = treadmillStatus.emuIncline,
            speed = treadmillStatus.speed,
            incline = treadmillStatus.incline?.toDouble(),
            treadmillConnected = treadmillStatus.treadmillConnected,
        )
        val programMsg = com.precor.treadmill.data.remote.models.ProgramMessage(
            program = programState.program,
            running = programState.running,
            paused = programState.paused,
            completed = programState.completed,
            currentInterval = programState.currentInterval,
            intervalElapsed = programState.intervalElapsed,
            totalElapsed = programState.totalElapsed,
            totalDuration = programState.totalDuration,
        )
        voiceViewModel.updateTreadmillState(
            status = statusMsg,
            program = programMsg,
            sessionActive = sessionState.active,
            sessionElapsed = sessionState.elapsed,
            sessionDistance = sessionState.distance,
            sessionVertFeet = sessionState.vertFeet,
            sessionCalories = sessionState.calories,
            heartRate = if (treadmillStatus.hrmConnected) treadmillStatus.heartRate else 0,
            userWeightLbs = activeProfile?.weightLbs,
            vestWeightLbs = activeProfile?.vestLbs ?: 0.0,
        )
    }

    // Wire profileChanged to VoiceViewModel so config is invalidated on profile switch
    LaunchedEffect(Unit) {
        viewModel.profileChanged.collect {
            voiceViewModel.onProfileChanged()
        }
    }

    // Wait for DataStore to load before deciding start destination
    val url = serverUrl ?: return
    if (voiceInputPreference == null) return

    // Prewarm the active running-screen background photo + integral sampler off the UI thread
    // while on Lobby/Profiles so the first Home -> Run swap incurs zero JPEG decode jank.
    val bgKey by serverPreferences.backgroundImage.collectAsState(initial = "ridge")
    LaunchedEffect(bgKey) {
        val bgRes = com.precor.treadmill.ui.theme.Backgrounds.resFor(bgKey)
        kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.Default) {
            com.precor.treadmill.ui.screens.running.RunBackgroundCache.prewarm(context.resources, bgRes)
        }
    }

    // Fetch the server's last profile so the picker can mark it ("Last here") and send it
    // straight to Home when tapped. It never skips the picker: see startDestinationFor.
    var checkedActiveProfile by remember { mutableStateOf(false) }
    LaunchedEffect(url) {
        if (url.isNotBlank() && !checkedActiveProfile) {
            viewModel.fetchActiveProfile()
            // Small delay for the network call to complete
            kotlinx.coroutines.delay(500)
            checkedActiveProfile = true
        }
    }

    // Fixed at first composition: a later change (setup saving the URL) would rebuild the graph
    // under the setup screen's own navigate and leave a duplicate picker on the back stack.
    val startDestination = remember { startDestinationFor(url) }

    // Current route for tab bar highlighting
    val backStackEntry by navController.currentBackStackEntryAsState()
    val currentRoute = backStackEntry?.destination?.route ?: startDestination

    // Settings sheet
    val settingsSheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var showSettings by remember { mutableStateOf(false) }

    // Chat sheet
    val chatSheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var showChat by remember { mutableStateOf(false) }

    // Map VoiceState enum to string for existing components
    val voiceState = when (voiceStateEnum) {
        VoiceState.IDLE -> "idle"
        VoiceState.CONNECTING -> "connecting"
        VoiceState.LISTENING -> "listening"
        VoiceState.PROCESSING -> "processing"
        VoiceState.SPEAKING -> "speaking"
    }

    // Toast
    var toastMsg by remember { mutableStateOf("") }
    var toastVisible by remember { mutableStateOf(false) }
    val showToast: (String) -> Unit = { msg ->
        toastMsg = msg
        toastVisible = true
    }

    // Auto-dismiss toast
    LaunchedEffect(toastVisible) {
        if (toastVisible) {
            kotlinx.coroutines.delay(8000)
            toastVisible = false
        }
    }

    // Also collect toasts from ViewModel
    LaunchedEffect(Unit) {
        viewModel.toast.collect { msg ->
            showToast(msg)
        }
    }
    LaunchedEffect(Unit) {
        voiceViewModel.toast.collect { msg ->
            showToast(msg)
        }
    }

    // Auto-navigate to Running when a workout or belt starts/resumes from Lobby
    // (edge-triggered so tapping Home while a workout is already running never fights the user).
    val latestRoute by rememberUpdatedState(currentRoute)
    val workoutAutoNavTracker = remember { WorkoutAutoNavTracker() }
    LaunchedEffect(wsConnected) {
        if (!wsConnected) workoutAutoNavTracker.reset()
    }
    val navigateToRunningIfInLobby: () -> Unit = {
        if (latestRoute == Routes.LOBBY) {
            showChat = false
            showSettings = false
            navController.navigate(Routes.RUNNING) {
                launchSingleTop = true
            }
        }
    }
    LaunchedEffect(programState, sessionState) {
        val snapshot = WorkoutAutoNavSnapshot(
            programRunning = programState.running,
            programPaused = programState.paused,
            programName = programState.program?.name,
            programDuration = programState.totalDuration,
            programElapsed = programState.totalElapsed,
            sessionActive = sessionState.active,
            currentInterval = programState.currentInterval,
        )
        if (workoutAutoNavTracker.onSnapshot(snapshot, latestRoute)) {
            navigateToRunningIfInLobby()
        }
    }
    LaunchedEffect(Unit) {
        voiceViewModel.workoutStarted.collect {
            navigateToRunningIfInLobby()
        }
    }
    LaunchedEffect(Unit) {
        viewModel.workoutStarted.collect {
            navigateToRunningIfInLobby()
        }
    }

    // Orientation detection
    val isLandscape = LocalConfiguration.current.orientation == Configuration.ORIENTATION_LANDSCAPE

    val latestWakeGate by rememberUpdatedState(onWakeWordScreenAllowed)
    LaunchedEffect(currentRoute) { latestWakeGate(wakeWordAllowedOn(currentRoute)) }

    // Back to the start screen with nothing under it. The idle return ends nothing: the picker
    // sends the same profile straight back to Home.
    val goToPicker: () -> Unit = {
        navController.navigate(Routes.PROFILES) {
            popUpTo(navController.graph.id) { inclusive = true }
            launchSingleTop = true
        }
    }

    // Log out ends everything: any voice conversation, the belt and the workout (saved like any
    // stopped workout). The start screen comes up at once; the stop finishes behind it.
    val logOut: () -> Unit = {
        voiceViewModel.dismissVoiceSession()
        viewModel.stopAndReset {}
        goToPicker()
    }

    // Navigation callbacks shared between NavRail and content
    val navigateTo: (String) -> Unit = { route ->
        if (route != currentRoute) {
            navController.navigate(route) {
                popUpTo(Routes.LOBBY)
                launchSingleTop = true
            }
        }
    }

    // See-through running HUD: no rail at all — the HUD is full-bleed and exits
    // via the top-left home chip (Peloton-style).
    val hideRail = isLandscape && currentRoute == Routes.RUNNING &&
        com.precor.treadmill.ui.screens.running.SEE_THROUGH_MAP

    val navRail = @Composable {
        NavRail(
            currentRoute = currentRoute,
            voiceState = voiceState,
            onNavigate = navigateTo,
            onVoiceToggle = { handleVoiceToggle(null) },
            onSettingsToggle = {
                showSettings = true
                scope.launch { settingsSheetState.show() }
            },
            activeProfile = activeProfile,
            guestMode = guestMode,
            workoutActive = sessionState.active || programState.running,
        )
    }

    // Keep Lobby and Running warm once visited so swapping Home <-> Run never tears down
    // and cold-recreates either Compose tree or resizes the outgoing screen by 56 dp.
    var lobbyVisited by remember { mutableStateOf(false) }
    var runningVisited by remember { mutableStateOf(false) }
    if (currentRoute == Routes.LOBBY) lobbyVisited = true
    if (currentRoute == Routes.RUNNING) runningVisited = true

    val persistentLobby = @Composable {
                LobbyScreen(
                    onNavigateToRun = {
                        navigateTo(Routes.RUNNING)
                    },
                    viewModel = viewModel,
                    isVisible = currentRoute == Routes.LOBBY,
                    voiceState = voiceStateEnum,
                    voiceInputEnabled = voiceInputEnabled,
                    onVoiceToggle = handleVoiceToggle,
                    onOpenSettings = {
                        showSettings = true
                        scope.launch { settingsSheetState.show() }
                    },
                    onManageProfiles = { navigateTo(Routes.PROFILES) },
                    onSwitchProfile = logOut,
                )
    }

    val persistentRunning = @Composable {
                RunningScreen(
                    viewModel = viewModel,
                    onVoiceToggle = handleVoiceToggle,
                    voiceState = voiceStateEnum,
                    onExitToHome = { navigateTo(Routes.LOBBY) },
                    isVisible = currentRoute == Routes.RUNNING,
                )
    }

    val navHostContent = @Composable {
        NavHost(
            navController = navController,
            startDestination = startDestination,
            enterTransition = { EnterTransition.None },
            exitTransition = { ExitTransition.None },
            popEnterTransition = { EnterTransition.None },
            popExitTransition = { ExitTransition.None },
        ) {
            composable(Routes.SETUP) {
                SetupScreen(
                    onConnected = {
                        navController.navigate(Routes.PROFILES) {
                            popUpTo(Routes.SETUP) { inclusive = true }
                        }
                    }
                )
            }
            composable(Routes.PROFILES) {
                ProfilePickerScreen(
                    onProfileSelected = {
                        navController.navigate(Routes.LOBBY) {
                            popUpTo(Routes.PROFILES) { inclusive = true }
                        }
                    },
                    viewModel = viewModel,
                )
            }
            composable(Routes.LOBBY) {
                // Rendered by persistent KeepAliveLayer to keep Home warm across swaps.
            }
            composable(Routes.RUNNING) {
                // Rendered by persistent KeepAliveLayer to keep Run warm across swaps.
            }
            composable(Routes.DEBUG) {
                DebugScreen(viewModel = viewModel)
            }
        }
    }

    val showChrome = currentRoute != Routes.SETUP && currentRoute != Routes.PROFILES

    // Home or a paused or finished run left alone for five minutes hands the treadmill back to the
    // profile picker for whoever walks up next. Nothing is ended here: the owner can pick
    // themselves and carry on; anyone else is asked before the paused workout ends.
    val activityClock = rememberActivityClock()
    // A system Back gesture changes screens without a touch reaching the app.
    LaunchedEffect(currentRoute) { activityClock.touch() }
    val beltMoving = (treadmillStatus.emulate && treadmillStatus.emuSpeed > 0) || (treadmillStatus.speed ?: 0.0) > 0.0
    IdleReturnEffect(
        eligible = idleReturnEligible(
            route = currentRoute,
            beltMoving = beltMoving,
            programRunning = programState.running,
            programPaused = programState.paused,
            voiceActive = voiceStateEnum != VoiceState.IDLE,
            sheetOpen = showSettings || showChat,
        ),
        clock = activityClock,
    ) { goToPicker() }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(colors.bg)
            .recordActivity(activityClock),
    ) {
        if (isLandscape) {
            Column(modifier = Modifier.fillMaxSize()) {
                if (showChrome) {
                    DisconnectBanner(connected = wsConnected)
                }
                Box(modifier = Modifier.weight(1f).fillMaxWidth()) {
                    if (!showChrome) {
                        navHostContent()
                    } else {
                        val fullBleedRun = com.precor.treadmill.ui.screens.running.SEE_THROUGH_MAP
                        KeepAliveLayer(
                            visible = !(fullBleedRun && currentRoute == Routes.RUNNING),
                            modifier = Modifier.fillMaxSize(),
                        ) {
                            Row(modifier = Modifier.fillMaxSize()) {
                                // Home carries its own header (Ask Treddy, profile menu with Settings).
                                if (currentRoute != Routes.LOBBY) navRail()
                                Box(modifier = Modifier.weight(1f).fillMaxHeight()) {
                                    navHostContent()
                                    if (lobbyVisited) {
                                        KeepAliveLayer(
                                            visible = currentRoute == Routes.LOBBY,
                                            modifier = Modifier.fillMaxSize(),
                                        ) {
                                            persistentLobby()
                                        }
                                    }
                                    if (!fullBleedRun && runningVisited) {
                                        KeepAliveLayer(
                                            visible = currentRoute == Routes.RUNNING,
                                            modifier = Modifier.fillMaxSize(),
                                        ) {
                                            persistentRunning()
                                        }
                                    }
                                }
                            }
                        }
                        if (fullBleedRun && runningVisited) {
                            KeepAliveLayer(
                                visible = currentRoute == Routes.RUNNING,
                                modifier = Modifier.fillMaxSize(),
                            ) {
                                persistentRunning()
                            }
                        }
                    }
                }
            }
        } else {
            Column(modifier = Modifier.fillMaxSize()) {
                if (showChrome) {
                    DisconnectBanner(connected = wsConnected)
                }
                Box(modifier = Modifier.weight(1f).fillMaxWidth()) {
                    navHostContent()
                    if (showChrome) {
                        if (lobbyVisited) {
                            KeepAliveLayer(
                                visible = currentRoute == Routes.LOBBY,
                                modifier = Modifier.fillMaxSize(),
                            ) {
                                persistentLobby()
                            }
                        }
                        if (runningVisited) {
                            KeepAliveLayer(
                                visible = currentRoute == Routes.RUNNING,
                                modifier = Modifier.fillMaxSize(),
                            ) {
                                persistentRunning()
                            }
                        }
                    }
                }
                if (showChrome && currentRoute != Routes.LOBBY) navRail()
            }
        }

        // Toast overlay
        ToastBanner(
            message = toastMsg,
            visible = toastVisible,
            modifier = Modifier
                .align(Alignment.TopCenter)
                .statusBarsPadding(),
        )
    }

    // Settings bottom sheet
    if (showSettings) {
        SettingsSheet(
            sheetState = settingsSheetState,
            onDismiss = { showSettings = false },
            onNavigateToDebug = {
                navController.navigate(Routes.DEBUG) {
                    popUpTo(Routes.LOBBY)
                    launchSingleTop = true
                }
            },
            onToast = showToast,
            voiceInputEnabled = voiceInputEnabled,
            microphonePermissionGranted = microphonePermissionGranted,
            onVoiceInputEnabledChange = { enabled ->
                if (!enabled) onVoiceInputDisabled()
                voiceViewModel.setVoiceInputEnabled(enabled)
                scope.launch { serverPreferences.setVoiceInputEnabled(enabled) }
                if (enabled && !microphonePermissionGranted) {
                    requestMicrophonePermission(false, null)
                }
            },
            onRequestMicrophonePermission = {
                requestMicrophonePermission(false, null)
            },
            viewModel = viewModel,
        )
    }

    // Chat bottom sheet
    if (showChat) {
        ChatSheet(
            sheetState = chatSheetState,
            onDismiss = { showChat = false },
            onToast = showToast,
            onSend = viewModel::sendChat,
        )
    }
}

/**
 * Keeps [content] composed in memory when [visible] is false while unplacing its LayoutNodes
 * (`isPlaced = false`): zero draw calls, zero pointer hit-testing, zero accessibility semantics,
 * and skipped background re-measures, while preserving all remembered state and caches across swaps.
 */
@Composable
private fun KeepAliveLayer(
    visible: Boolean,
    modifier: Modifier = Modifier,
    content: @Composable () -> Unit,
) {
    Layout(
        content = content,
        modifier = if (visible) modifier else Modifier.clearAndSetSemantics {},
    ) { measurables, constraints ->
        if (!visible) {
            layout(0, 0) {}
        } else {
            val placeables = measurables.map { it.measure(constraints) }
            layout(constraints.maxWidth, constraints.maxHeight) {
                placeables.forEach { it.placeRelative(0, 0) }
            }
        }
    }
}
