package com.precor.treadmill

import android.Manifest
import android.graphics.Bitmap
import android.media.AudioManager
import androidx.compose.ui.test.assertIsOff
import androidx.compose.ui.test.assertIsOn
import androidx.compose.ui.test.assertIsSelected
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
import com.precor.treadmill.data.local.PersonPrefs
import com.precor.treadmill.data.remote.models.RunRecord
import com.precor.treadmill.data.remote.models.CreateProfileRequest
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import java.io.File
import kotlin.math.abs
import org.junit.After
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.koin.core.context.GlobalContext

/** The whole app, on the fake board, as two people take turns. */
@RunWith(AndroidJUnit4::class)
class PersonSwitchTest {
    @get:Rule val compose = createEmptyComposeRule()

    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val app = instrumentation.targetContext
    private val store: LocalTreadmillStore get() = GlobalContext.get().get()
    private lateinit var activity: ActivityScenario<MainActivity>

    @Before
    fun open() {
        for (p in listOf(
            Manifest.permission.RECORD_AUDIO, Manifest.permission.BLUETOOTH_CONNECT,
            Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.POST_NOTIFICATIONS,
        )) instrumentation.uiAutomation.grantRuntimePermission(app.packageName, p)
        store.getProfiles().filter { it.name in PEOPLE }.forEach { store.deleteProfile(it.id) }
        PEOPLE.forEach { name -> if (store.getProfiles().none { it.name == name }) store.createProfile(CreateProfileRequest(name = name)) }
        activity = ActivityScenario.launch(MainActivity::class.java)
    }

    @After
    fun close() = activity.close()

    private fun waitFor(what: String, timeoutMs: Long = 15_000, ready: () -> Boolean) =
        compose.waitUntil(what, timeoutMs, ready)

    private fun shows(text: String) = compose.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()

    private fun pick(name: String) {
        waitFor("the tile for $name") { shows(name) }
        compose.onAllNodes(hasText(name) and hasClickAction())[0].performClick()
    }

    private fun switchTo(name: String) {
        compose.onNodeWithContentDescription("Profile and settings").performClick()
        pick(name)
        waitFor("$name to be active") { store.getActiveProfile().profile?.name == name }
        compose.waitForIdle()
    }

    private fun openSettings() {
        compose.onNodeWithContentDescription("Profile and settings").performClick()
        compose.onNodeWithContentDescription("Settings", substring = true).performClick()
        waitFor("settings") { shows("Voice Input") }
    }

    private fun screen(name: String): Bitmap {
        compose.waitForIdle()
        Thread.sleep(500) // the photo fades in outside Compose's clock
        val shot = instrumentation.uiAutomation.takeScreenshot().copy(Bitmap.Config.ARGB_8888, false)
        File(app.filesDir, "shots").apply { mkdirs() }.resolve("$name.png").outputStream()
            .use { shot.compress(Bitmap.CompressFormat.PNG, 100, it) }
        return shot
    }

    /** Mean colour difference per channel, 0 to 255. */
    private fun differ(a: Bitmap, b: Bitmap): Double {
        var sum = 0L
        var n = 0
        for (x in 0 until a.width step 16) for (y in 0 until a.height step 16) {
            val (p, q) = a.getPixel(x, y) to b.getPixel(x, y)
            for (s in listOf(0, 8, 16)) { sum += abs((p shr s and 255) - (q shr s and 255)); n++ }
        }
        return sum.toDouble() / n
    }

    private fun recording() =
        app.getSystemService(AudioManager::class.java).activeRecordingConfigurations.isNotEmpty()

    @Test
    fun switchingPersonChangesTheBackgroundAndSettings() {
        pick(ANN)
        waitFor("the lobby") { shows("RECENT") }
        store.updatePrefs { PersonPrefs(backgroundImage = "lake", trailThickness = "thin", smartassMode = true, voiceInputEnabled = false) }
        val anns = screen("ann-lobby")
        openSettings()
        compose.onNodeWithText("Voice Input").performScrollTo().assertIsOff()
        compose.onNodeWithText("Thin").performScrollTo().assertIsSelected()
        screen("ann-settings")
        instrumentation.uiAutomation.performGlobalAction(android.accessibilityservice.AccessibilityService.GLOBAL_ACTION_BACK)
        waitFor("settings to close") { !shows("Voice Input") }

        switchTo(BEN)
        val bens = screen("ben-lobby")
        openSettings()
        compose.onNodeWithText("Voice Input").performScrollTo().assertIsOn()
        screen("ben-settings")
        instrumentation.uiAutomation.performGlobalAction(android.accessibilityservice.AccessibilityService.GLOBAL_ACTION_BACK)
        waitFor("settings to close") { !shows("Voice Input") }

        switchTo(ANN)
        val again = screen("ann-again")
        assertTrue("a different photo for Ben: ${differ(anns, bens)}", differ(anns, bens) > 10)
        assertTrue("Ann's again: ${differ(anns, again)}", differ(anns, again) < 5)
    }

    @Test
    fun switchingToSomeoneWithVoiceOffLetsGoOfTheMicrophone() {
        pick(ANN)
        waitFor("the lobby") { shows("RECENT") }
        store.updatePrefs { it.copy(voiceInputEnabled = false) }
        switchTo(BEN)
        waitFor("the wake word to listen", 30_000) { recording() }
        switchTo(ANN)
        waitFor("the microphone to be free", 3_000) { !recording() }
        Thread.sleep(1_500)
        assertFalse("still free", recording())
        switchTo(BEN)
        waitFor("the wake word to listen again", 30_000) { recording() }
    }

    @Test
    fun aRunStoredWhileTheLobbyShowsAppearsThere() {
        pick(ANN)
        waitFor("the lobby") { shows("RECENT") }
        val hills = Program(name = "Evening Hills", intervals = listOf(Interval("Walk", 600.0, 3.0, 1.0)))
        assertFalse(shows("Evening Hills"))
        store.recordProgramLoaded(hills)
        store.recordCompletedRun(RunRecord(id = "r${System.nanoTime()}", elapsed = 60.0, endedAt = "2026-12-22T10:00:00Z", programName = "Evening Hills"), hills)
        waitFor("the run") { shows("Evening Hills") }
        switchTo(BEN)
        waitFor("Ben's own list") { !shows("Evening Hills") }
    }

    private companion object {
        const val ANN = "Ann Test"
        const val BEN = "Ben Test"
        val PEOPLE = listOf(ANN, BEN)
    }
}
