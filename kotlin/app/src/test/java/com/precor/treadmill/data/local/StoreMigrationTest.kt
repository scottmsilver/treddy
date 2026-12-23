package com.precor.treadmill.data.local

import com.precor.treadmill.di.AppJson
import java.io.File
import java.io.IOException
import java.time.Instant
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class StoreMigrationTest {
    @get:Rule val tmp = TemporaryFolder()
    private val files = StoreFiles(AppJson)
    private var now = Instant.parse("2026-12-22T12:00:00Z")
    private var ids = 0

    private val root get() = File(tmp.root, "local_store")
    private val backup get() = File(tmp.root, "local_store.v1-backup")

    private fun migration() = StoreMigration(tmp.root, files, { now }) { "%08d-0000-4000-8000-000000000000".format(++ids) }

    private fun v1(name: String, text: String) = File(root, name).apply { parentFile!!.mkdirs(); writeText(text) }

    private fun entry(id: String, name: String, mph: Double = 3.0, elapsed: Double = 0.0) =
        """{"id":"$id","program":{"name":"$name","intervals":[{"name":"x","duration":600.0,"speed":$mph,"incline":1.0}]},"last_elapsed":$elapsed}"""

    private val twoRuns = """[{"id":"r-1","elapsed":600.0,"program_name":"Hills"},{"id":"r1530","elapsed":505.0}]"""

    private fun three(extra: String = "") = v1(
        "profiles.json",
        """{"profiles":[{"id":"p-aaaaaaaaaa","name":"Ann"},{"id":"1","name":"Bob"},{"id":"p-cccccccccc","name":"Cy"}],"activeProfileId":"p-aaaaaaaaaa"$extra}""",
    )

    /** Runs the migration and reads back what is on disk, by person's name. */
    private fun migrate(): Pair<DeviceDoc, Map<String, ProfileData>> {
        val m = migration()
        m.commit(m.plan()!!)
        return onDisk()
    }

    private fun onDisk(): Pair<DeviceDoc, Map<String, ProfileData>> {
        val paths = StorePaths(tmp.root)
        val device = (files.read<DeviceDoc>(paths.device) as ReadResult.Ok).value
        val people = paths.profiles.listFiles().orEmpty().map { d ->
            val p = (files.read<com.precor.treadmill.data.remote.models.Profile>(paths.profile(d.name)) as ReadResult.Ok).value
            assertEquals(d.name, p.id)
            assertTrue(StoreIds.isUuid(p.id))
            ProfileData(
                p,
                (files.read<WorkoutsDoc>(paths.workouts(p.id)) as ReadResult.Ok).value.workouts,
                (files.read<HistoryDoc>(paths.history(p.id)) as ReadResult.Ok).value.history,
                (files.read<RunsDoc>(paths.runs(p.id)) as ReadResult.Ok).value.runs,
            )
        }
        return device to people.associateBy { it.profile!!.name }
    }

    @Test
    fun oneProfile() {
        v1("profiles.json", """{"profiles":[{"id":"1","name":"Bob","weight_lbs":180.0}]}""")
        v1("history.json", """{"history":[${entry("h-1", "Hills", elapsed = 90.0)}],"runs":$twoRuns,"activeHistoryId":"h-1","activeWalkedSec":30.0}""")
        val (device, people) = migrate()
        val bob = people.getValue("Bob")
        assertEquals(180.0, bob.profile!!.weightLbs, 0.0)
        assertEquals(listOf("r-1", "r1530"), bob.runs.map { it.id })
        assertEquals(StoreIds.historyId(bob.profile!!.id, bob.history[0].program!!), bob.history[0].id)
        assertEquals(90.0, bob.history[0].lastElapsed, 0.0)
        assertEquals(bob.profile!!.id, device.activeProfileId)
        assertEquals(bob.history[0].id, device.activeHistoryId)
        assertEquals(30.0, device.activeWalkedSec, 0.0)
        assertEquals(2, device.storeVersion)
        assertTrue(StoreIds.isUuid(device.installId))
        assertFalse("v1 files are gone once migrated", File(root, "history.json").exists())
        assertTrue(File(backup, "history.json").isFile)
    }

    @Test
    fun threeProfiles_runsGoToProfile1_workoutsGoToAll() {
        three()
        v1("history.json", """{"history":[${entry("h-1", "Hills")}],"runs":$twoRuns}""")
        v1("workouts.json", """{"workouts":[{"id":"w-1","name":"Mine","times_used":4}]}""")
        val (device, people) = migrate()
        assertEquals(2, people.getValue("Bob").runs.size)
        assertEquals(1, people.getValue("Bob").history.size)
        for (n in listOf("Ann", "Cy")) {
            assertTrue(people.getValue(n).runs.isEmpty())
            assertTrue(people.getValue(n).history.isEmpty())
        }
        val workouts = people.values.map { it.workouts.single() }
        assertEquals(3, workouts.map { it.id }.toSet().size)
        assertTrue(workouts.all { it.name == "Mine" && it.timesUsed == 4 })
        assertEquals(people.getValue("Ann").profile!!.id, device.activeProfileId)
    }

    @Test
    fun noProfile1_runsGoToTheActiveProfile() {
        v1("profiles.json", """{"profiles":[{"id":"p-a","name":"Ann"},{"id":"p-b","name":"Bob"}],"activeProfileId":"p-b"}""")
        v1("history.json", """{"runs":$twoRuns}""")
        val people = migrate().second
        assertEquals(2, people.getValue("Bob").runs.size)
        assertEquals(0, people.getValue("Ann").runs.size)
    }

    @Test
    fun guestActive_staysGuest() {
        three(""","guestMode":true""")
        v1("history.json", """{"runs":$twoRuns}""")
        val (device, people) = migrate()
        assertTrue(device.guestMode)
        assertEquals(2, people.getValue("Bob").runs.size)
    }

    @Test
    fun runsWithoutAProfilesFile_keepTheNameTheOldAppShowed() {
        v1("history.json", """{"runs":$twoRuns}""")
        assertEquals(2, migrate().second.getValue("Scott").runs.size)
    }

    @Test
    fun freshInstall_hasNoProfiles() {
        val m = migration()
        val plan = m.plan()!!
        assertTrue(plan.profiles.isEmpty())
        assertNull(plan.device.activeProfileId)
        m.commit(plan)
        assertNull(migration().plan())
        assertFalse(backup.exists())
    }

    @Test
    fun tornTmpIsIgnored() {
        three()
        v1("history.json", """{"runs":$twoRuns}""")
        v1("history.json.tmp", """{"runs":[{"id":"r-9","el""")
        assertEquals(2, migrate().second.getValue("Bob").runs.size)
        assertFalse(File(root, "history.json.tmp").exists())
    }

    @Test
    fun twoOldEntriesForOneProgram_becomeOne_keepingTheNewest() {
        three()
        v1("history.json", """{"history":[${entry("h-new", "Hills", elapsed = 50.0)},${entry("h-old", "Hills", elapsed = 5.0)}],"activeHistoryId":"h-old"}""")
        val (device, people) = migrate()
        val only = people.getValue("Bob").history.single()
        assertEquals(50.0, only.lastElapsed, 0.0)
        assertEquals(only.id, device.activeHistoryId)
    }

    @Test
    fun anEntryWithoutAProgramSurvives() {
        three()
        v1("history.json", """{"history":[{"id":"h-1","prompt":"a"},{"id":"h-2","prompt":"b"}]}""")
        assertEquals(listOf("a", "b"), migrate().second.getValue("Bob").history.map { it.prompt })
    }

    @Test
    fun avatarMovesWithItsProfile() {
        three()
        val bytes = byteArrayOf(1, 2, 3)
        File(root, "avatars").mkdirs()
        File(root, "avatars/p-cccccccccc.jpg").writeBytes(bytes)
        val cy = migrate().second.getValue("Cy").profile!!.id
        assertArrayEquals(bytes, StorePaths(tmp.root).avatar(cy).readBytes())
        assertFalse(File(root, "avatars").exists())
    }

    @Test
    fun crashBeforeDeviceJson_redoesTheMigration() {
        three()
        v1("history.json", """{"runs":$twoRuns}""")
        val saved = root.listFiles()!!.associate { it.name to it.readText() }
        migrate()
        File(root, "device.json").delete()
        saved.forEach { (n, t) -> v1(n, t) }
        val people = migrate().second
        assertEquals(3, people.size)
        assertEquals(3, File(root, "profiles").listFiles()!!.size)
        assertEquals(2, people.getValue("Bob").runs.size)
    }

    @Test
    fun crashRightAfterTheCommit_isCleanedUpOnTheNextStart() {
        three()
        val text = """{"runs":$twoRuns}"""
        v1("history.json", text)
        migrate()
        v1("history.json", text) // as if it had not been deleted yet
        val m = migration()
        assertNull(m.plan())
        m.cleanUp(onDisk().first)
        assertFalse(File(root, "history.json").exists())
        // Different content is not a leftover: an older app wrote it. Leave it alone.
        v1("history.json", """{"runs":[]}""")
        m.cleanUp(onDisk().first)
        assertTrue(File(root, "history.json").exists())
    }

    @Test
    fun corruptHistory_migratesTheRest_andKeepsTheBackupForever() {
        three()
        v1("history.json", """{"runs":[{"id":"r-1"""")
        v1("workouts.json", """{"workouts":[{"id":"w-1","name":"Mine"}]}""")
        val (device, people) = migrate()
        assertEquals("Mine", people.getValue("Ann").workouts.single().name)
        assertTrue(device.keepBackup)
        now = now.plusSeconds(400L * 86_400)
        migration().cleanUp(device)
        assertTrue(File(backup, "history.json").isFile)
    }

    @Test
    fun backupIsDeletedAfter30Days_notBefore() {
        three()
        val device = migrate().first
        now = now.plusSeconds(30L * 86_400 - 60)
        migration().cleanUp(device)
        assertTrue(backup.exists())
        now = now.plusSeconds(120)
        migration().cleanUp(device)
        assertFalse(backup.exists())
    }

    @Test
    fun aFailedCommitThrows_leavesV1_andCanBeRepeated() {
        three()
        v1("history.json", """{"runs":$twoRuns}""")
        val m = migration()
        val plan = m.plan()!!
        val blocker = File(root, "device.json.tmp").apply { mkdirs() }
        assertThrows(IOException::class.java) { m.commit(plan) }
        assertTrue(File(root, "history.json").isFile)
        blocker.delete()
        m.commit(plan)
        assertEquals(2, onDisk().second.getValue("Bob").runs.size)
    }

    @Test
    fun aLostDeviceFileDoesNotLoseThePeople() {
        three()
        v1("history.json", """{"runs":$twoRuns}""")
        migrate()
        for (text in listOf(null, "{\"install")) {
            File(root, "device.json").apply { if (text == null) delete() else writeText(text) }
            assertNull("must not start over", migration().plan())
        }
    }
}
