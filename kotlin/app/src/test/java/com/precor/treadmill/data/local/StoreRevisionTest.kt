package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.*
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** Screens reload when the store says something changed, so it must say so, and only then. */
class StoreRevisionTest {
    @get:Rule val tmp = TemporaryFolder()

    private val store by lazy { LocalTreadmillStore(tmp.newFolder("files")) }

    private val hills = Program(name = "Hills", intervals = listOf(Interval("Walk", 600.0, 3.0, 1.0)))

    private fun <T> moves(what: String, change: () -> T): T {
        val before = store.revision.value
        return change().also { assertTrue(what, store.revision.value != before) }
    }

    private fun keeps(what: String, call: () -> Unit) {
        val before = store.revision.value
        call()
        assertEquals(what, before, store.revision.value)
    }

    @Test fun everyChangePeopleCanSeeMovesTheRevision() {
        val sam = moves("add") { store.createProfile(CreateProfileRequest(name = "Sam")) }.id
        moves("pick") { store.selectProfile(sam) }
        moves("edit") { store.updateProfile(sam, UpdateProfileRequest(color = "#000000")) }
        moves("weight") { store.updateUser(UpdateUserRequest(weightLbs = 201)) }
        val workout = moves("save") { store.saveWorkout(SaveWorkoutRequest(program = hills)) }.workout!!.id
        moves("rename") { store.renameWorkout(workout, "Big Hills") }
        moves("use") { store.markWorkoutUsed(workout) }
        moves("load") { store.recordProgramLoaded(hills) }
        moves("run") {
            store.recordCompletedRun(RunRecord(id = "r", elapsed = 60.0, endedAt = "2026-12-22T10:00:00Z", programName = "Hills"))
        }
        moves("delete workout") { store.deleteWorkout(workout) }
        moves("photo") { store.saveAvatar(sam, byteArrayOf(1)) }
        moves("no photo") { store.deleteAvatar(sam) }
        moves("guest") { store.startGuest() }
        val gale = moves("convert") { store.convertGuest(ConvertGuestRequest(name = "Gale")) }.id
        moves("delete person") { store.deleteProfile(gale) }
    }

    @Test fun readsAndRefusedChangesDoNot() {
        val sam = store.createProfile(CreateProfileRequest(name = "Sam")).id
        store.selectProfile(sam)
        store.recordProgramLoaded(hills)
        keeps("reads") { store.getWorkouts(); store.getHistory(); store.getRuns(); store.getProfiles(); store.getActiveProfile() }
        keeps("pick again") { store.selectProfile(sam) }
        keeps("last person") { store.deleteProfile(sam) }
        keeps("unknown workout") { store.deleteWorkout("nope") }
        keeps("board bookkeeping") { store.noteSessionStarted(); store.noteSessionEnded(); store.noteNoRunComing() }
        store.noteSessionStarted()
        keeps("mid-workout") { store.startGuest() }
    }

    @Test fun theWalkerMovesOnlyWhenSomeoneElseStepsUp() {
        fun walker(change: () -> Unit) = store.walker.value.let { before -> change(); store.walker.value - before }
        val sam = store.createProfile(CreateProfileRequest(name = "Sam")).id
        val alex = store.createProfile(CreateProfileRequest(name = "Alex")).id
        store.selectProfile(sam)
        assertEquals(0, walker { store.selectProfile(sam); store.updatePrefs { it.copy(smartassMode = true) } })
        assertEquals(1, walker { store.selectProfile(alex) })
        assertEquals(1, walker { store.startGuest() })
        assertEquals("the same person, now with a name", 0, walker { store.convertGuest(ConvertGuestRequest(name = "Gale")) })
        assertEquals("another guest", 1, walker { store.startGuest() })
        assertEquals(0, walker { store.convertGuest(ConvertGuestRequest(intoProfileId = sam)) })
        assertEquals("deleted while active", 1, walker { store.deleteProfile(sam) })
        assertEquals("deleted while not", 0, walker { store.getProfiles().last().id.let(store::deleteProfile) })
    }
}
