package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.*
import java.io.File
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** Each person's display and voice settings. */
class PersonPrefsTest {
    @get:Rule val tmp = TemporaryFolder()

    private val dir by lazy { tmp.newFolder("files") }

    private fun open() = LocalTreadmillStore(dir)

    private fun LocalTreadmillStore.add(name: String) = createProfile(CreateProfileRequest(name = name)).id

    private fun prefsFile(owner: String) = StorePaths(dir).prefs(owner)

    @Test fun eachPersonHasTheirOwn_andSwitchingSwitchesThem() {
        val store = open()
        val (sam, alex) = store.add("Sam") to store.add("Alex")
        store.selectProfile(sam)
        store.updatePrefs { it.copy(voiceInputEnabled = false) }
        store.selectProfile(alex)
        assertEquals(PersonPrefs(), store.prefs.value)
        store.selectProfile(sam)
        assertFalse(store.prefs.value.voiceInputEnabled)
    }

    @Test fun theySurviveARestart_andAreRightFromTheFirstRead() {
        val store = open()
        store.selectProfile(store.add("Sam"))
        store.updatePrefs { it.copy(voiceInputEnabled = false, backgroundImage = "lake") }
        assertEquals(PersonPrefs(voiceInputEnabled = false, backgroundImage = "lake"), open().prefs.value)
    }

    @Test fun aNewGuestStartsWithTheStandardOnes() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.updatePrefs { it.copy(smartassMode = true) }
        store.startGuest()
        assertEquals(PersonPrefs(), store.prefs.value)
        store.updatePrefs { it.copy(voiceInputEnabled = false) }
        assertFalse(open().prefs.value.voiceInputEnabled)
        store.selectProfile(sam)
        store.startGuest()
        assertEquals(PersonPrefs(), store.prefs.value)
        assertEquals(PersonPrefs(), open().prefs.value)
    }

    @Test fun aGuestWhoBecomesAPersonKeepsTheirs() {
        val store = open()
        store.selectProfile(store.add("Sam"))
        store.startGuest()
        store.updatePrefs { it.copy(trailThickness = "thin") }
        store.convertGuest(ConvertGuestRequest(name = "Gale"))
        assertEquals("thin", store.prefs.value.trailThickness)
        assertEquals("thin", open().prefs.value.trailThickness)
    }

    @Test fun aGuestWhoJoinsSomeoneTakesTheirs() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.updatePrefs { it.copy(backgroundImage = "lake") }
        store.startGuest()
        store.updatePrefs { it.copy(backgroundImage = "dune") }
        store.convertGuest(ConvertGuestRequest(intoProfileId = sam))
        assertEquals("lake", store.prefs.value.backgroundImage)
        assertEquals("lake", open().prefs.value.backgroundImage)
    }

    @Test fun namesOnDiskAreTheOnesInTheSpec() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.updatePrefs { PersonPrefs("a", "b", true, false, "c", true) }
        assertEquals(
            setOf(
                "background_image", "trail_thickness", "smartass_mode", "voice_input_enabled",
                "wake_word_sensitivity", "hands_free_workout_commands",
            ),
            Json.parseToJsonElement(prefsFile(sam).readText()).jsonObject.keys,
        )
    }

    @Test fun oddFilesReadAsStandard() {
        val sam = open().run { add("Sam").also(::selectProfile) }
        prefsFile(sam).writeText("""{"voice_input_enabled":null,"background_image":null,"smartass_mode":1,"later":[2]}""")
        assertEquals(PersonPrefs(smartassMode = true), open().prefs.value)

        prefsFile(sam).writeText("""{"background_im""")
        val store = open()
        assertEquals(PersonPrefs(), store.prefs.value)
        store.updatePrefs { it.copy(backgroundImage = "lake") }
        assertEquals("lake", open().prefs.value.backgroundImage)
        assertTrue(prefsFile(sam).parentFile!!.list()!!.any { "prefs.json.unreadable-" in it })
    }

    @Test fun aFailedSaveStillApplies_andIsSavedWithTheNextChange() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        val inTheWay = File(prefsFile(sam), "x").apply { mkdirs() }
        store.updatePrefs { it.copy(voiceInputEnabled = false) }
        assertFalse(store.prefs.value.voiceInputEnabled)
        inTheWay.parentFile!!.deleteRecursively()
        store.updatePrefs { it.copy(smartassMode = true) }
        assertEquals(PersonPrefs(voiceInputEnabled = false, smartassMode = true), open().prefs.value)
    }

    @Test fun oneOddSettingDoesNotTurnVoiceBackOn() {
        val sam = open().run { add("Sam").also(::selectProfile) }
        prefsFile(sam).writeText("""{"voice_input_enabled":false,"smartass_mode":[],"background_image":"lake"}""")
        assertEquals(PersonPrefs(voiceInputEnabled = false, backgroundImage = "lake"), open().prefs.value)
    }

    @Test fun aGuestWithOnlySettingsBringsNothingToMerge() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.startGuest()
        store.updatePrefs { it.copy(backgroundImage = "lake") }
        File(StorePaths(dir).workouts(sam), "x").mkdirs() // nothing can be saved here
        store.convertGuest(ConvertGuestRequest(intoProfileId = sam))
        assertEquals("Sam", store.getActiveProfile().profile?.name)
    }
}
