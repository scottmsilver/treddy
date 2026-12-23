package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.*
import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class PerProfileStoreTest {
    @get:Rule val tmp = TemporaryFolder()

    private val dir by lazy { tmp.newFolder("files") }
    private val root get() = File(dir, "local_store")

    private fun open() = LocalTreadmillStore(dir)

    private fun LocalTreadmillStore.add(name: String) = createProfile(CreateProfileRequest(name = name)).id

    private fun program(name: String, seconds: Double = 600.0) =
        Program(name = name, intervals = listOf(Interval("Walk", seconds, 3.0, 1.0)))

    private fun run(id: String, program: String = "Hills", elapsed: Double = 300.0) = RunRecord(
        id = id, endedAt = "2026-12-22T10:00:00Z", elapsed = elapsed, distance = 0.5,
        endReason = "user_stop", programName = program,
    )

    private fun LocalTreadmillStore.runIds() = getRuns().map { it.id }

    /** Makes every write under [f] fail, even for root: a file stands where a directory must be. */
    private fun <T> withUnwritable(f: File, block: () -> T): T {
        val aside = File(f.parentFile, "${f.name}.aside")
        val moved = f.exists() && f.renameTo(aside)
        f.parentFile!!.mkdirs()
        f.writeText("in the way")
        try {
            return block()
        } finally {
            f.delete()
            if (moved) aside.renameTo(f)
        }
    }

    @Test fun eachProfileSeesOnlyItsOwnRunsHistoryAndWorkouts() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        store.recordProgramLoaded(program("Hills"))
        store.saveWorkout(SaveWorkoutRequest(program = program("Hills")))
        assertTrue(store.recordCompletedRun(run("r1"), program("Hills")))

        store.selectProfile(alex)
        assertTrue(store.getRuns().isEmpty() && store.getHistory().isEmpty() && store.getWorkouts().isEmpty())
        store.recordCompletedRun(run("r2", "Flat"), program("Flat"))

        val again = open()
        assertEquals(alex, again.getUser().id)
        assertEquals(listOf("r2"), again.runIds())
        again.selectProfile(sam)
        assertEquals(listOf("r1"), again.runIds())
        assertEquals(listOf("Hills"), again.getHistory().map { it.program!!.name })
        assertEquals(1, again.getWorkouts().size)
    }

    @Test fun guestStartsEmptyEachTime() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.startGuest()
        store.updateUser(UpdateUserRequest(weightLbs = 200))
        store.recordCompletedRun(run("g1"), program("Hills"))
        assertEquals(listOf("g1"), store.runIds())
        store.selectProfile(sam)
        assertTrue(store.getRuns().isEmpty())

        store.startGuest()
        assertTrue(store.getRuns().isEmpty() && store.getHistory().isEmpty())
        assertEquals(UserProfile(id = "", weightLbs = 154, vestLbs = 0), store.getUser())
        assertTrue(open().getRuns().isEmpty())
    }

    @Test fun reenteringGuestWhileGuestKeepsItsRuns() {
        val store = open()
        store.startGuest()
        store.recordCompletedRun(run("g1"))
        assertTrue(store.startGuest().ok)
        assertEquals(listOf("g1"), store.runIds())
        assertEquals(listOf("g1"), open().runIds())
    }

    @Test fun runGoesToWhoeverStartedTheSession_evenAfterARestartAndASwitch() {
        val first = open()
        val sam = first.add("Sam")
        val alex = first.add("Alex")
        first.selectProfile(sam)
        first.recordProgramLoaded(program("Hills"))
        first.noteSessionStarted()

        val store = open()
        assertTrue(store.selectProfile(alex).ok)
        store.recordCompletedRun(run("r1"), program("Hills"), lastElapsedSec = 300.0)
        assertTrue(store.getRuns().isEmpty())
        assertTrue(store.getHistory().isEmpty())
        store.selectProfile(sam)
        assertEquals(listOf("r1"), store.runIds())
        assertEquals(300.0, store.getHistory().single().lastElapsed, 0.01)
    }

    @Test fun switchingIsRefusedWhileLive() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        assertTrue(store.sessionLive.value)
        assertEquals(GenericOkResponse(ok = false, error = "workout active"), store.selectProfile(alex))
        assertEquals("workout active", store.startGuest().error)
        assertTrue("picking yourself again is fine", store.selectProfile(sam).ok)
        assertEquals(sam, store.getUser().id)

        store.noteSessionEnded()
        assertTrue(store.selectProfile(alex).ok)
    }

    @Test fun switchingIsAllowedWithTheLinkDown_andTheRunStillGoesToTheWalker() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        store.noteLinkLost()
        assertTrue(store.selectProfile(alex).ok)
        store.noteSessionStarted() // back in range, still walking
        store.noteSessionEnded()
        store.recordCompletedRun(run("r1"))
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(sam)
        assertEquals(listOf("r1"), store.runIds())
    }

    @Test fun cannotDeleteTheWalkerMidWorkout() {
        val store = open()
        val sam = store.add("Sam")
        store.add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        assertEquals("workout active", store.deleteProfile(sam).error)
        store.noteLinkLost()
        assertEquals("workout active", store.deleteProfile(sam).error)
        store.noteNoRunComing()
        assertTrue(store.deleteProfile(sam).ok)
        assertFalse(File(root, "profiles/$sam").exists())
        assertEquals(listOf("Alex"), open().getProfiles().map { it.name })
        assertEquals("Alex", open().getActiveProfile().profile!!.name)
    }

    @Test fun ownerClearsWhenTheRunIsStored_orTheBoardIsIdle() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        for ((id, end) in listOf<Pair<String, () -> Unit>>(
            "after a run" to {
                store.noteSessionEnded()
                store.recordCompletedRun(run("sam1"))
                store.noteRunAcknowledged()
            },
            "after idle" to { store.noteNoRunComing() },
        )) {
            store.selectProfile(sam)
            store.noteSessionStarted()
            end()
            store.selectProfile(alex)
            store.recordCompletedRun(run("alex $id"))
            assertTrue(id, "alex $id" in store.runIds())
        }
    }

    @Test fun aRunHandedOverDuringTheNextWorkoutGoesToTheEarlierWalker() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        store.noteSessionEnded()
        store.selectProfile(alex)
        store.noteSessionStarted()
        store.recordCompletedRun(run("sam1"))
        store.noteRunAcknowledged()
        store.noteSessionEnded()
        store.recordCompletedRun(run("alex1"))
        assertEquals(listOf("alex1"), store.runIds())
        store.selectProfile(sam)
        assertEquals(listOf("sam1"), store.runIds())
    }

    @Test fun replayedRunIsStoredOnce() {
        val store = open()
        store.selectProfile(store.add("Sam"))
        store.recordProgramLoaded(program("Hills"))
        assertTrue(store.recordCompletedRun(run("r1"), program("Hills")))
        assertTrue(store.recordCompletedRun(run("r1").copy(endedAt = "later"), program("Hills")))
        assertEquals(1, store.getRuns().size)

        store.recordCompletedRun(run("r2", elapsed = 500.0), program("Hills"))
        store.recordCompletedRun(run("r1"), program("Hills"))
        assertEquals(listOf("r2", "r1"), store.runIds())
        assertEquals("an old run doesn't move the cursor back", 500.0, store.getHistory().single().lastElapsed, 0.01)
    }

    @Test fun failedRunWriteReturnsFalse_andTheRetryStoresIt() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.noteSessionStarted()
        store.noteSessionEnded()
        assertFalse(withUnwritable(File(root, "profiles/$sam")) { store.recordCompletedRun(run("r1")) })
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(store.add("Alex"))
        assertTrue(store.recordCompletedRun(run("r1")))
        val again = open()
        again.selectProfile(sam)
        assertEquals(listOf("r1"), again.runIds())
    }

    @Test fun noProfiles_staysEmpty_andUserIsGuestDefaults() {
        repeat(2) {
            val store = open()
            assertTrue(store.getProfiles().isEmpty())
            assertEquals(ActiveProfileResponse(profile = null, guestMode = false), store.getActiveProfile())
            assertEquals(UserProfile(id = "", weightLbs = 154, vestLbs = 0), store.getUser())
        }
    }

    @Test fun convertGuest_toNewProfile_movesRuns() {
        val store = open()
        store.startGuest()
        val h = store.recordProgramLoaded(program("Hills"))
        store.noteSessionStarted()
        store.recordCompletedRun(run("g1"), program("Hills"))
        val p = store.convertGuest(ConvertGuestRequest(name = "Kim", weightLbs = 130.0))

        store.noteSessionEnded()
        store.recordCompletedRun(run("g2", elapsed = 400.0), program("Hills"), lastElapsedSec = 400.0)
        val again = open()
        assertEquals(p.id, again.getUser().id)
        assertEquals(130, again.getUser().weightLbs)
        assertEquals(listOf("g2", "g1"), again.runIds())
        assertNotEquals(h.id, again.getHistory().single().id)
        assertEquals(400.0, again.getHistory().single().lastElapsed, 0.01)
        assertFalse(File(root, "guest").exists())
    }

    @Test fun convertGuest_intoExisting_mergesWithoutDuplicates_andRekeysHistory() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        val samEntry = store.recordProgramLoaded(program("Hills"))
        store.recordCompletedRun(run("s1"), program("Hills"))
        store.saveWorkout(SaveWorkoutRequest(program = program("Hills")))
        store.startGuest()
        store.recordProgramLoaded(program("Hills"))
        store.recordCompletedRun(run("g1", elapsed = 500.0), program("Hills"))
        store.recordProgramLoaded(program("Flat"))
        store.saveWorkout(SaveWorkoutRequest(program = program("Hills")))

        assertEquals(sam, store.convertGuest(ConvertGuestRequest(intoProfileId = sam)).id)
        val again = open()
        assertEquals(1, again.getProfiles().size)
        assertEquals(listOf("g1", "s1"), again.runIds())
        assertEquals(1, again.getWorkouts().size)
        assertEquals(listOf("Flat", "Hills"), again.getHistory().map { it.program!!.name })
        assertEquals(500.0, again.getHistoryById(samEntry.id)!!.lastElapsed, 0.01)
    }

    @Test fun convertGuest_thatFails_leavesTheGuestAndNoSecondCopy() {
        val store = open()
        store.startGuest()
        store.recordCompletedRun(run("g1"))
        // device.json.tmp as a directory: only the last write of the conversion fails.
        val block = File(root, "device.json.tmp").apply { mkdirs() }
        assertThrows(java.io.IOException::class.java) { store.convertGuest(ConvertGuestRequest(name = "Kim")) }
        assertTrue(store.getProfiles().isEmpty())
        assertEquals(listOf("g1"), store.runIds())
        block.delete()
        store.convertGuest(ConvertGuestRequest(name = "Kim"))
        assertEquals(listOf("g1"), open().runIds())
        assertEquals(1, open().getProfiles().size)
    }

    @Test fun moreThan200RunsAnd50HistoryEntriesAreKept() {
        val store = open()
        store.selectProfile(store.add("Sam"))
        repeat(210) { store.recordCompletedRun(run("r$it", "P${it % 60}"), program("P${it % 60}")) }
        assertEquals(210, open().getRuns().size)
        assertEquals(60, open().getHistory().size)
    }

    private fun writeV1() {
        root.mkdirs()
        File(root, "profiles.json").writeText("""{"profiles":[{"id":"1","name":"Sam"}],"activeProfileId":"1"}""")
        File(root, "history.json").writeText("""{"runs":[{"id":"old","elapsed":60,"program_name":"Hills"}]}""")
    }

    @Test fun failedMigrationKeepsDataInMemory_refusesDurableWrites_thenCommitsOnTheNextWrite() {
        writeV1()
        // A directory where the commit point's temporary file goes.
        val block = File(root, "device.json.tmp").apply { mkdirs() }
        val store = open()
        assertEquals(listOf("old"), store.runIds())
        assertFalse(store.recordCompletedRun(run("r1")))
        assertThrows(Exception::class.java) { store.add("Alex") }
        store.recordProgramLoaded(program("Hills"))
        assertFalse(File(root, "device.json").exists())
        assertTrue(File(root, "history.json").exists())
        block.delete()
        assertTrue(store.recordCompletedRun(run("r1")))
        val again = open()
        assertEquals(listOf("r1", "old"), again.runIds())
        assertEquals(1, again.getHistory().size)
        assertEquals(listOf("Sam"), again.getProfiles().map { it.name })
        assertFalse(File(root, "history.json").exists())
    }

    @Test fun anUnreadableFileIsKeptBesideItsReplacement() {
        val first = open()
        val sam = first.add("Sam")
        first.selectProfile(sam)
        first.recordCompletedRun(run("r1"))
        val runs = File(root, "profiles/$sam/runs.json")
        runs.writeText("{broken")

        val store = open()
        assertTrue(store.getRuns().isEmpty())
        assertEquals("nothing is touched until a write needs the name", "{broken", runs.readText())
        assertTrue(store.recordCompletedRun(run("r2")))
        assertEquals(listOf("r2"), open().runIds())
        val kept = runs.parentFile!!.listFiles()!!.single { "unreadable" in it.name }
        assertEquals("{broken", kept.readText())
    }

    @Test fun aLostDeviceFileOrProfileFileDoesNotLosePeople() {
        val first = open()
        val sam = first.add("Sam")
        first.selectProfile(sam)
        first.recordCompletedRun(run("r1"))
        File(root, "device.json").writeText("")
        File(root, "profiles/$sam/profile.json").writeText("")
        val store = open()
        assertEquals(sam, store.getUser().id)
        assertEquals(listOf("r1"), store.runIds())
    }

    @Test fun aDeviceFileWithoutItsVersionDoesNotLosePeople() {
        val first = open()
        val sam = first.add("Sam")
        first.selectProfile(sam)
        first.recordCompletedRun(run("r1"))
        File(root, "device.json").writeText("{}")
        val store = open()
        assertEquals(sam, store.getUser().id)
        assertEquals(listOf("r1"), store.runIds())
    }

    @Test fun aRunSentAgainAfterASwitchStaysWithItsWalkerOnly() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        store.noteSessionEnded()
        store.selectProfile(alex)
        assertTrue(store.recordCompletedRun(run("r1")))
        // The acknowledgement was lost, so the board sends it again.
        assertTrue(store.recordCompletedRun(run("r1")))
        assertTrue(store.getRuns().isEmpty())
        assertTrue(store.getHistory().isEmpty())
    }

    @Test fun aWorkoutTooShortToLeaveARunDoesNotClaimTheNextOne() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        store.noteSessionEnded()
        store.selectProfile(alex)
        store.noteSessionStarted()
        store.noteSessionEnded()
        store.recordCompletedRun(run("alex1"))
        assertEquals(listOf("alex1"), store.runIds())
    }

    @Test fun aRunFromAGuestWhoLeftDoesNotReachTheNextGuest() {
        val store = open()
        val sam = store.add("Sam")
        store.startGuest()
        store.noteSessionStarted()
        store.noteLinkLost()
        store.selectProfile(sam)
        store.startGuest()
        store.noteSessionStarted() // back in range: the first guest's workout is still going
        store.convertGuest(ConvertGuestRequest(name = "Kim"))
        store.noteSessionEnded()
        repeat(2) { assertTrue("the board may forget it", store.recordCompletedRun(run("g1"))) }
        assertTrue(store.getRuns().isEmpty())
        store.noteRunAcknowledged()
        store.recordCompletedRun(run("kim1"))
        assertEquals(listOf("kim1"), store.runIds())
    }

    @Test fun anOwnerThatCouldNotBeSavedIsSavedLater() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        store.selectProfile(sam)
        val block = File(root, "device.json.tmp").apply { mkdirs() }
        store.noteSessionStarted()
        block.delete()
        store.noteSessionStarted()
        val again = open()
        again.selectProfile(alex)
        again.recordCompletedRun(run("r1"))
        assertTrue(again.getRuns().isEmpty())
    }

    @Test fun convertGuest_keepsFilesItCouldNotRead() {
        val first = open()
        first.startGuest()
        first.recordCompletedRun(run("g1"))
        File(root, "guest/runs.json").writeText("{broken")
        open().convertGuest(ConvertGuestRequest(name = "Kim"))
        assertTrue(root.walkTopDown().any { it.isFile && it.readText() == "{broken" })
        assertTrue(open().getRuns().isEmpty())
    }

    @Test fun convertGuest_intoExisting_thatFails_changesNothing() {
        val store = open()
        val sam = store.add("Sam")
        store.selectProfile(sam)
        store.recordCompletedRun(run("s1"))
        store.startGuest()
        store.recordCompletedRun(run("g1"))
        val block = File(root, "device.json.tmp").apply { mkdirs() }
        assertThrows(java.io.IOException::class.java) { store.convertGuest(ConvertGuestRequest(intoProfileId = sam)) }
        block.delete()
        assertEquals(listOf("g1"), store.runIds())
        val again = open()
        again.selectProfile(sam)
        assertEquals(listOf("s1"), again.runIds())
    }

    @Test fun anOldBoardBackupGoesToTheMigratedOwner_evenOnALaterStart() {
        root.mkdirs()
        File(root, "profiles.json").writeText(
            """{"profiles":[{"id":"1","name":"Sam"},{"id":"p-2","name":"Alex"}],"activeProfileId":"p-2"}""",
        )
        open()
        File(dir, LocalTreadmillStore.AUTO_IMPORT_FILENAME).writeText(
            """{"runs":[{"id":"old","elapsed":60,"program_name":"Hills"}]}""",
        )
        val store = open()
        assertEquals("Alex", store.getActiveProfile().profile!!.name)
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(store.getProfiles().single { it.name == "Sam" }.id)
        assertEquals(1, store.getRuns().size)
    }

    @Test fun anOldProfileIdCannotReachOutsideTheAvatarFolder() {
        root.mkdirs()
        File(dir, "secret.jpg").writeText("not yours")
        File(root, "avatars").mkdirs()
        File(root, "profiles.json").writeText("""{"profiles":[{"id":"../../secret","name":"Sam"}],"activeProfileId":"1"}""")
        val store = open()
        assertFalse(store.avatarFile(store.getProfiles().single().id).exists())
    }

    @Test fun theSameWalkOnAnotherDayIsAnotherRun_butARunSentTwiceIsNot() {
        val store = open()
        store.selectProfile(store.add("Sam"))
        val key = BoardRunKey(1, 1800, 2_400_000, 1500, "completed", 7)
        val first = store.runId(key)
        assertEquals("sent again before the board let it go", first, store.runId(key))
        assertEquals("even after a restart", first, open().runId(key))
        store.recordCompletedRun(run(first))
        store.noteRunAcknowledged()
        // The board was switched off and counts from 1 again.
        assertNotEquals(first, store.runId(key))
        // Nor may a lost device.json bring the old ids back.
        File(root, "device.json").delete()
        assertNotEquals(first, open().runId(key))
    }

    @Test fun aReplayDoesNotTakeOverALiveWorkout() {
        val store = open()
        val sam = store.add("Sam")
        val alex = store.add("Alex")
        val kim = store.add("Kim")
        store.selectProfile(sam)
        store.noteSessionStarted()
        store.noteSessionEnded()
        store.recordCompletedRun(run("sam1")) // the acknowledgement is lost
        store.selectProfile(alex)
        store.noteSessionStarted()
        store.noteLinkLost()
        store.selectProfile(kim)
        store.noteSessionStarted()
        store.recordCompletedRun(run("sam1"))
        store.noteRunAcknowledged()
        store.noteSessionEnded()
        store.recordCompletedRun(run("alex1"))
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(alex)
        assertEquals(listOf("alex1"), store.runIds())
    }

    @Test fun oldRunsWithoutIdsAllSurviveAMerge() {
        root.mkdirs()
        File(root, "profiles.json").writeText("""{"profiles":[{"id":"1","name":"Sam"}],"activeProfileId":"1"}""")
        File(root, "history.json").writeText("""{"runs":[{"elapsed":60},{"elapsed":90}]}""")
        val store = open()
        val sam = store.getUser().id
        store.startGuest()
        store.recordCompletedRun(run("g1"))
        store.convertGuest(ConvertGuestRequest(intoProfileId = sam))
        assertEquals(3, store.getRuns().size)
    }

    @Test fun aLostDeviceFileBesideOldFilesDoesNotDeletePeoplesRuns() {
        writeV1()
        val first = open()
        first.recordCompletedRun(run("new"))
        writeV1()
        File(root, "device.json").delete()
        open()
        assertTrue(root.walkTopDown().any { it.name == "runs.json" && "\"new\"" in it.readText() })
    }

    @Test fun at5000RunsAnd2000Entries_aWriteAndAHistoryReadEachStayUnder100ms() {
        val store = open()
        val sam = store.add("Sam")
        val files = StoreFiles(com.precor.treadmill.di.AppJson)
        val paths = StorePaths(dir)
        val big = { n: Int -> Program(name = "P$n", intervals = List(12) { Interval("Part $it", 60.0 + n, 3.0, 1.0) }) }
        files.write(paths.runs(sam), RunsDoc(List(5000) { run("r$it", "P${it % 2000}") }))
        files.write(paths.history(sam), HistoryDoc(List(2000) { HistoryEntry(id = "h$it", program = big(it)) }))
        val loaded = open()
        loaded.selectProfile(sam)
        assertEquals(5000, loaded.getRuns().size)

        fun medianMs(block: (Int) -> Unit): Long {
            repeat(10, block)
            return List(5) { i -> System.nanoTime().let { t -> block(100 + i); (System.nanoTime() - t) / 1_000_000 } }.sorted()[2]
        }
        val write = medianMs { loaded.recordCompletedRun(run("new$it", "Manual")) }
        val read = medianMs { loaded.getHistory() }
        assertTrue("write took $write ms", write < 100)
        assertTrue("read took $read ms", read < 100)
    }
}
