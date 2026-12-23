package com.precor.treadmill

import android.Manifest
import android.graphics.Bitmap
import androidx.compose.ui.test.SemanticsNodeInteraction
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.CreateProfileRequest
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.RunRecord
import com.precor.treadmill.data.sync.SyncEngine
import com.precor.treadmill.data.sync.SyncStatus
import com.precor.treadmill.ui.screens.household.WHO_CAN_SEE
import java.io.File
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.koin.core.context.GlobalContext

/**
 * The household screens on the uiTest build, against a scripted stand-in for the sync server on
 * the address that build has (`localhost:8791`), with the simulated belt.
 */
@RunWith(AndroidJUnit4::class)
class HouseholdTest {
    @get:Rule val compose = createEmptyComposeRule()

    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val app = instrumentation.targetContext
    private val store: LocalTreadmillStore get() = GlobalContext.get().get()
    private val engine: SyncEngine get() = GlobalContext.get().get()
    private val api: TreadmillApi get() = GlobalContext.get().get()
    private lateinit var activity: ActivityScenario<MainActivity>
    private val server = FakeSyncServer()

    @Before
    fun open() {
        for (p in listOf(
            Manifest.permission.RECORD_AUDIO, Manifest.permission.BLUETOOTH_CONNECT,
            Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.POST_NOTIFICATIONS,
        )) instrumentation.uiAutomation.grantRuntimePermission(app.packageName, p)
        if (store.getProfiles().none { it.name == SAM }) store.createProfile(CreateProfileRequest(name = SAM))
        store.getProfiles().filter { it.name != SAM }.forEach { store.deleteProfile(it.id) }
        store.selectProfile(store.getProfiles().single().id)
        forget()
        activity = ActivityScenario.launch(MainActivity::class.java)
        compose.waitUntil("the picker", 15_000) { shows(SAM) }
        compose.onAllNodes(hasText(SAM) and hasClickAction())[0].performClick()
        compose.waitUntil("the lobby", 15_000) { shows("RECENT") }
    }

    @After
    fun close() {
        activity.close()
        forget()
        server.close()
    }

    /** The engine lives as long as the process, so each test hands it back as it found it. */
    private fun forget() = runBlocking {
        engine.cancelPairing().join()
        engine.leave().join()
    }

    private fun shows(text: String) =
        compose.onAllNodesWithText(text, substring = true).fetchSemanticsNodes().isNotEmpty()

    private fun await(text: String, timeoutMs: Long = 20_000) = compose.waitUntil(text, timeoutMs) { shows(text) }

    private fun node(text: String): SemanticsNodeInteraction = compose.onNodeWithText(text, substring = true)

    private fun openSettings() {
        compose.onNodeWithContentDescription("Profile and settings").performClick()
        compose.onNodeWithContentDescription("Settings", substring = true).performClick()
        await("Voice Input")
        node("HOUSEHOLD").performScrollTo()
    }

    private fun tap(text: String) {
        await(text)
        node(text).performScrollTo().performClick()
    }

    /** Brings the whole section into the sheet before a picture of it. */
    private fun sheet(name: String, last: String) {
        await(last)
        node(last).performScrollTo()
        shot(name)
    }

    private fun shot(name: String) {
        compose.waitForIdle()
        Thread.sleep(700) // sheets and dialogs animate outside Compose's clock
        save(name)
    }

    private fun save(name: String) {
        val bitmap = instrumentation.uiAutomation.takeScreenshot()
        File(app.filesDir, "shots").apply { mkdirs() }.resolve("household-$name.png").outputStream()
            .use { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }
    }

    private fun addTreadmill() {
        tap("Add to a household")
        await("Name this treadmill")
        shot("2-name")
        compose.onNodeWithText("Continue").performClick()
        await("7K3M-Q9XZ")
    }

    private fun walk() = store.recordCompletedRun(
        RunRecord(id = java.util.UUID.randomUUID().toString(), endedAt = "2026-12-23T07:30:00Z", elapsed = 600.0, distance = 0.5),
    )

    @Test
    fun addLinkAndLeave() {
        walk()
        openSettings()
        sheet("1-not-added", "Add to a household")
        addTreadmill()
        shot("3-code")

        server.pairingState = "done" // the phone approves
        await("Added to Home")
        shot("4-added")
        compose.onNodeWithText("Done").performClick()
        await("All runs are online")
        sheet("5-up-to-date", "Leave household")
        assertTrue(server.runsSaved > 0)

        server.pairingState = "waiting"
        tap("Link my phone")
        await("7K3M-Q9XZ")
        shot("6-link-code")
        server.pairingState = "done"
        await("Phone linked")
        compose.onNodeWithText("Done").performClick()

        server.fault = 503
        walk()
        await("1 run waiting · server problem")
        sheet("7-waiting", "Leave household")
        server.fault = null

        tap("Leave household")
        await("Leave the household?")
        shot("8-leave")
        compose.onNodeWithText("Leave").performClick()
        await("See everyone's runs online")
    }

    @Test
    fun removalFromTheWebsiteSaysSo() {
        openSettings()
        addTreadmill()
        server.pairingState = "done"
        await("Added to Home")
        compose.onNodeWithText("Done").performClick()

        server.removed = true
        walk()
        await("This treadmill was taken out of the household. Everything is still on this tablet.")
        sheet("9-removed", "Add again")
        assertTrue(store.getRuns().isNotEmpty())
    }

    @Test
    fun addingAPersonOnAHouseholdTreadmillSaysWhoCanSee() {
        openSettings()
        addTreadmill()
        server.pairingState = "done"
        await("Added to Home")
        compose.onNodeWithText("Done").performClick()
        await("All runs are online")
        instrumentation.uiAutomation.performGlobalAction(android.accessibilityservice.AccessibilityService.GLOBAL_ACTION_BACK)
        compose.waitUntil("settings to close", 10_000) { !shows("Voice Input") }

        compose.onNodeWithContentDescription("Profile and settings").performClick()
        compose.onNodeWithContentDescription("Add a profile", substring = true).performClick()
        compose.waitUntil("the picker", 10_000) { shows("Add profile") }
        compose.onAllNodes(hasText("Add profile") and hasClickAction())[0].performClick()
        await(WHO_CAN_SEE)
        shot("10-add-person")
        compose.onNodeWithText("Cancel").performClick()
    }

    @Test
    fun theCodeClosesWhenTheBeltStarts() {
        openSettings()
        addTreadmill()
        try {
            runBlocking { api.startProgramWithBody(Program(name = "Walk", intervals = listOf(Interval("Walk", 600.0, 1.0, 0.0)))) }
            // The run screen never stops animating, so the clock is stepped by hand from here.
            compose.mainClock.autoAdvance = false
            compose.waitUntil("the dialog to go", 15_000) {
                compose.mainClock.advanceTimeBy(100)
                store.sessionLive.value && !shows("7K3M-Q9XZ") && shows("Stop")
            }
            node("Stop").assertIsDisplayed()
            compose.mainClock.advanceTimeBy(1_000)
            Thread.sleep(700)
            save("11-belt-started")
            // Closed, not given up: the phone may be approving this very moment.
            assertTrue(engine.status.value is SyncStatus.Pairing)
        } finally {
            runBlocking {
                api.stopProgram()
                api.reset()
                api.awaitSessionEnd()
            }
        }
    }

    private companion object {
        const val SAM = "Sam Test"
    }
}

/** Just enough of docs/sync/device-api.json. */
private class FakeSyncServer : AutoCloseable {
    @Volatile var pairingState = "waiting"
    @Volatile var fault: Int? = null
    @Volatile var removed = false
    @Volatile var runsSaved = 0

    private val web = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = answer(request)
        }
        start(8791)
    }

    private fun reply(body: String, code: Int = 200) = MockResponse().setResponseCode(code).setBody(body)

    private fun answer(request: RecordedRequest): MockResponse {
        val path = request.path.orEmpty()
        val body = request.body.readUtf8()
        if (path == "/v1/treadmill") return MockResponse().setResponseCode(204)
        fault?.let { return reply("{}", it) }
        if (removed) return reply("""{"error":"removed"}""", 401)
        return when (path) {
            "/v1/pairings" -> {
                val key = if ("\"treadmill\"" in body) "\"key\":\"tsd_AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8\"," else ""
                val qr = QR.joinToString(",") { "\"$it\"" }
                reply("""{"id":"p1",$key"code":"7K3M-Q9XZ","url":"$URL","qr":[$qr],"expires_in":600,"poll_every":1}""", 201)
            }
            "/v1/pairings/p1" -> reply("""{"state":"$pairingState"}""")
            "/v1/people" -> reply("""{"household":"Home","treadmill":"Treadmill","people":[]}""")
            "/v1/runs" -> {
                val runs = JSONObject(body).getJSONArray("runs")
                val ids = (0 until runs.length()).joinToString(",") { "\"${runs.getJSONObject(it).getString("id")}\"" }
                runsSaved += runs.length()
                reply("""{"saved":[$ids],"refused":[]}""")
            }
            else -> reply("""{"error":"unknown"}""", 404)
        }
    }

    override fun close() = web.shutdown()

    private companion object {
        const val URL = "https://sync.example/link/7K3MQ9XZ"

        /** A real QR code of [URL], so a screenshot of the dialog can be read back. */
        val QR = listOf(
            "11111110101011110111101111111",
            "10000010101011001100101000001",
            "10111010010010001011101011101",
            "10111010111000110101001011101",
            "10111010001010101001001011101",
            "10000010011011011111101000001",
            "11111110101010101010101111111",
            "00000000100000011101000000000",
            "10110111001111011110001001011",
            "11110000111001110111011010001",
            "11100110111011000000011010110",
            "10001101011000011011100000001",
            "00101111011000101110000001100",
            "11000000101100101001001000111",
            "10101010110001001111011010111",
            "01001101110100110000100100010",
            "10111111101110111001110111010",
            "01110100101000100010110101110",
            "10010011100101111100011110100",
            "00010100011011100110100110100",
            "01111110100011110011111111100",
            "00000000111000000111100011111",
            "11111110111100101001101011010",
            "10000010110101101010100011000",
            "10111010001010011110111110110",
            "10111010100111001111110011001",
            "10111010101101000100100100101",
            "10000010000011111000110101010",
            "11111110101010110111110101010",
        )
    }
}
