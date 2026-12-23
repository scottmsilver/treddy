package com.precor.treadmill.ble

import com.precor.treadmill.data.local.GpxParser
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.models.*
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayOutputStream
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

class LocalTreadmillStoreTest {

    @get:Rule
    val tmpDir = TemporaryFolder()

    @Test
    fun workoutsHistoryProfiles_persistAtomicallyAcrossReload() {
        val filesDir = tmpDir.newFolder("files")
        val store1 = LocalTreadmillStore(filesDir)
        store1.selectProfile(store1.createProfile(CreateProfileRequest(name = "Sam")).id)

        val prog = Program(
            name = "Morning Hills",
            manual = false,
            intervals = listOf(
                Interval("Warmup", 300.0, 3.0, 1.0),
                Interval("Climb", 600.0, 3.5, 6.0),
                Interval("Cooldown", 300.0, 2.5, 0.0),
            ),
        )
        val saved = store1.saveWorkout(SaveWorkoutRequest(program = prog, source = "manual"))
        assertTrue(saved.ok)
        val workoutId = saved.workout!!.id

        val hist = store1.recordProgramLoaded(prog, prompt = "hill walk")
        assertTrue(hist.saved)
        assertEquals(workoutId, hist.savedWorkoutId)

        // Update user metrics & create second profile
        val updatedUser = store1.updateUser(UpdateUserRequest(weightLbs = 172, vestLbs = 15))
        assertEquals(172, updatedUser.weightLbs)
        assertEquals(15, updatedUser.vestLbs)

        val p2 = store1.createProfile(CreateProfileRequest(name = "Alex", weightLbs = 140.0))
        assertEquals("Alex", p2.name)
        assertTrue(store1.saveAvatar(p2.id, byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x00)).ok)
        assertTrue(store1.avatarFile(p2.id).isFile)

        // Reload fresh instance from disk
        val store2 = LocalTreadmillStore(filesDir)
        assertEquals(1, store2.getWorkouts().size)
        assertEquals("Morning Hills", store2.getWorkouts()[0].name)
        assertEquals(1, store2.getHistory().size)
        assertEquals(172, store2.getUser().weightLbs)
        assertEquals(15, store2.getUser().vestLbs)
        assertEquals(2, store2.getProfiles().size)
        assertTrue(store2.getProfiles().first { it.id == p2.id }.hasAvatar)

        // Rename & delete workout
        assertTrue(store2.renameWorkout(workoutId, "Alpine Walk").ok)
        assertEquals("Alpine Walk", store2.getWorkouts()[0].name)
        assertTrue(store2.deleteWorkout(workoutId).ok)
        assertTrue(store2.getWorkouts().isEmpty())
    }

    @Test
    fun resumeSlice_splitsWalkedPrefixAndRemainingIntervals() {
        val filesDir = tmpDir.newFolder("resume")
        val store = LocalTreadmillStore(filesDir)
        val prog = Program(
            name = "Tempo",
            manual = false,
            intervals = listOf(
                Interval("Warmup", 300.0, 3.0, 1.0),
                Interval("Push", 600.0, 5.5, 2.0),
                Interval("Cool", 300.0, 2.5, 0.0),
            ),
        )
        val h = store.recordProgramLoaded(prog)
        store.recordCompletedRun(
            run = RunRecord(
                elapsed = 450.0,
                distance = 0.65,
                vertFeet = 40.0,
                calories = 85.0,
                endReason = "user_stop",
                programName = "Tempo",
                programCompleted = false,
            ),
            program = prog,
            lastInterval = 1,
            lastElapsedSec = 450.0,
        )

        val updated = store.getHistoryById(h.id)!!
        assertTrue(updated.isResumable)

        val slice = store.buildResumeSlice(h.id)
        assertNotNull(slice)
        assertEquals(2, slice!!.walkedPrefix.size)
        assertEquals(300.0, slice.walkedPrefix[0].duration, 0.1)
        assertEquals(150.0, slice.walkedPrefix[1].duration, 0.1)
        assertEquals(2, slice.remainingProgram.intervals.size)
        assertEquals(450.0, slice.remainingProgram.intervals[0].duration, 0.1)
        assertEquals(300.0, slice.remainingProgram.intervals[1].duration, 0.1)
    }

    private val steady40 = Program(
        name = "40m Steady 2.7 mph @ 10.0%",
        manual = false,
        intervals = listOf(
            Interval("Warm-up", 180.0, 1.9, 5.0),
            Interval("Steady Main", 2040.0, 2.7, 10.0),
            Interval("Cool-down", 180.0, 1.8, 0.0),
        ),
    )

    private fun finished(name: String, elapsed: Double, completed: Boolean, manual: Boolean = false) = RunRecord(
        endedAt = "2026-12-17T14:49:06Z",
        elapsed = elapsed,
        distance = 2.1,
        calories = 455.0,
        endReason = if (completed) "program_complete" else "user_stop",
        programName = name,
        programCompleted = completed,
        isManual = manual,
    )

    // 2026-12-17: a mid-walk change replaced the board's program with one "Hold" interval
    // under the same name, and the finished walk was saved as a new 3:41 workout.
    @Test
    fun finishedRunOfAReshapedWorkout_staysWithTheWorkoutThatWasStarted() {
        val store = LocalTreadmillStore(tmpDir.newFolder("reshaped"))
        val h = store.recordProgramLoaded(steady40)
        val hold = steady40.copy(intervals = listOf(Interval("Hold 3.0@14%", 221.0, 3.0, 14.0)))

        store.recordCompletedRun(finished(steady40.name, 2660.0, completed = true), program = hold, lastElapsedSec = 2660.0)

        val history = store.getHistory()
        assertEquals(1, history.size)
        val entry = history[0]
        assertEquals(h.id, entry.id)
        assertEquals(steady40.intervals, entry.program!!.intervals)
        assertEquals(2400.0, entry.totalDuration, 0.1)
        assertEquals(true, entry.completed)
        assertEquals(2660.0, entry.lastRun!!.elapsed, 0.1)
    }

    @Test
    fun startedWorkoutIsRememberedAcrossARestart() {
        val dir = tmpDir.newFolder("restart")
        LocalTreadmillStore(dir).recordProgramLoaded(steady40)
        val hold = steady40.copy(intervals = listOf(Interval("Hold 2.7@13%", 798.0, 2.7, 13.0)))

        val store = LocalTreadmillStore(dir)
        store.recordCompletedRun(finished(steady40.name, 900.0, completed = false), program = hold, lastElapsedSec = 900.0)

        assertEquals(1, store.getHistory().size)
        assertEquals(steady40.intervals, store.getHistory()[0].program!!.intervals)
        assertEquals(900.0, store.getHistory()[0].lastElapsed, 0.1)
    }

    @Test
    fun resumedWorkout_picksUpItsCursorFromWhereItLeftOff() {
        val store = LocalTreadmillStore(tmpDir.newFolder("resumed"))
        val h = store.recordProgramLoaded(steady40)
        store.recordCompletedRun(finished(steady40.name, 600.0, completed = false), program = steady40, lastElapsedSec = 600.0)

        val slice = store.buildResumeSlice(h.id)!!
        store.markHistoryActive(h.id, walkedSec = slice.walkedPrefix.sumOf { it.duration })
        // The board runs only the remaining slice; its clock starts again at zero.
        store.recordCompletedRun(finished(steady40.name, 300.0, completed = false), program = slice.remainingProgram, lastElapsedSec = 300.0)

        assertEquals(1, store.getHistory().size)
        val entry = store.getHistory()[0]
        assertEquals(steady40.intervals, entry.program!!.intervals)
        assertEquals(900.0, entry.lastElapsed, 0.1)

        // The board reports the same run twice: it lands in the same place.
        store.recordCompletedRun(finished(steady40.name, 300.0, completed = false), program = slice.remainingProgram, lastElapsedSec = 300.0)
        assertEquals(900.0, store.getHistory()[0].lastElapsed, 0.1)
    }

    @Test
    fun aDifferentProgramOrAManualRunIsNotPinnedOnTheStartedWorkout() {
        val store = LocalTreadmillStore(tmpDir.newFolder("other"))
        store.recordProgramLoaded(steady40)
        val other = Program("Coach Hills", intervals = listOf(Interval("Hill", 600.0, 3.0, 8.0)))

        store.recordCompletedRun(finished("Coach Hills", 600.0, completed = true), program = other, lastElapsedSec = 600.0)
        val quick = Program("Quick Start", manual = true, intervals = listOf(Interval("Walk", 3600.0, 3.0, 0.0)))
        store.recordCompletedRun(finished("Quick Start", 60.0, completed = false, manual = true), program = quick, lastElapsedSec = 60.0)

        val names = store.getHistory().map { it.program!!.name }
        assertEquals(listOf("Coach Hills", steady40.name), names)
        assertEquals(null, store.getHistory().first { it.program!!.name == steady40.name }.lastRun)
    }

    @Test
    fun gpxParser_parsesRouteAndRejectsDoctype() {
        val gpx = """
            <?xml version="1.0" encoding="UTF-8"?>
            <gpx version="1.1">
              <trk>
                <name>Ridge Trail</name>
                <trkseg>
                  <trkpt lat="37.7749" lon="-122.4194"><ele>10.0</ele></trkpt>
                  <trkpt lat="37.7760" lon="-122.4194"><ele>16.0</ele></trkpt>
                  <trkpt lat="37.7775" lon="-122.4194"><ele>32.0</ele></trkpt>
                  <trkpt lat="37.7790" lon="-122.4194"><ele>32.0</ele></trkpt>
                </trkseg>
              </trk>
            </gpx>
        """.trimIndent()
        val res = GpxParser.parse(gpx.toByteArray())
        assertTrue(res.isSuccess)
        val prog = res.getOrThrow()
        assertEquals("Ridge Trail", prog.name)
        assertTrue(prog.intervals.isNotEmpty())
        assertTrue(prog.intervals.size <= GpxParser.MAX_INTERVALS)
        assertTrue(prog.intervals.any { it.incline >= 4.0 })

        val xxe = """<!DOCTYPE gpx [ <!ENTITY xxe "evil"> ]><gpx></gpx>"""
        assertTrue(GpxParser.parse(xxe.toByteArray()).isFailure)
    }

    @Test
    fun importBoardBackupJson_decodesHexAndJsonIdempotently_andAutoImportsOnStartup() {
        val filesDir = tmpDir.newFolder("backup_import")
        val entryHex = encodeTestBinaryEntryV2(
            id = "w1",
            name = "Board1 Hill",
            intervals = listOf(Triple("Climb", 300, 35 to 10)), // 3.5 mph, 5.0%
        )
        val runHex = encodeTestBinaryRunV4(
            id = "r1",
            programName = "Board1 Hill",
            elapsedSec = 300,
            distMilli = 290,
            vertTenths = 750,
            calsTenths = 600,
        )
        val backupJson = """
            {
              "format": "esp32tap-backup",
              "version": 1,
              "build": "a3c593bf7462",
              "workouts": ["$entryHex"],
              "history": ["$entryHex"],
              "runs": ["$runHex"]
            }
        """.trimIndent()

        // Place auto-import file in filesDir before constructing store
        val autoFile = File(filesDir, LocalTreadmillStore.AUTO_IMPORT_FILENAME)
        autoFile.writeText(backupJson)

        val beforeAnyone = LocalTreadmillStore(filesDir)
        assertTrue("With nobody to give it to, the file waits", autoFile.exists())
        beforeAnyone.selectProfile(beforeAnyone.createProfile(CreateProfileRequest(name = "Sam")).id)

        val store = LocalTreadmillStore(filesDir)
        assertFalse("Auto-import file must be renamed/removed after import", autoFile.exists())
        assertTrue(File(filesDir, "${LocalTreadmillStore.AUTO_IMPORT_FILENAME}.imported").exists())
        assertEquals(1, store.getWorkouts().size)
        assertEquals("Board1 Hill", store.getWorkouts()[0].name)
        assertEquals(3.5, store.getWorkouts()[0].program!!.intervals[0].speed, 0.01)
        assertEquals(5.0, store.getWorkouts()[0].program!!.intervals[0].incline, 0.01)
        assertEquals(1, store.getHistory().size)

        // Second import must be strictly idempotent (0 duplicates)
        val second = store.importBoardBackupJson(backupJson)
        assertEquals(0, second.workoutsImported)
        assertEquals(0, second.historyImported)
        assertEquals(0, second.runsImported)
        assertEquals(1, store.getWorkouts().size)
    }

    private fun encodeTestBinaryEntryV2(
        id: String,
        name: String,
        intervals: List<Triple<String, Int, Pair<Int, Int>>>,
    ): String {
        val out = ByteArrayOutputStream()
        fun u8(v: Int) = out.write(v and 0xFF)
        fun u32(v: Int) {
            val b = ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putInt(v).array()
            out.write(b)
        }
        fun str(s: String) {
            val b = s.toByteArray(Charsets.UTF_8)
            u8(b.size)
            out.write(b)
        }
        u8(2) // V_ENTRY = 2
        u8(0) // profile 0
        u32(1_700_000_000) // created
        u8(1) // source = generated
        u8(0) // completed = false
        u32(0) // last_interval
        u32(0) // last_elapsed_s
        u32(2) // times_used
        str(id)
        str("test prompt")
        u8(0) // manual = false
        u8(intervals.size)
        str(name)
        for ((ivName, dur, spdInc) in intervals) {
            str(ivName)
            u32(dur)
            u32(spdInc.first)
            u32(spdInc.second)
        }
        return out.toByteArray().joinToString("") { "%02x".format(it) }
    }

    private fun encodeTestBinaryRunV4(
        id: String,
        programName: String,
        elapsedSec: Int,
        distMilli: Int,
        vertTenths: Int,
        calsTenths: Int,
    ): String {
        val out = ByteArrayOutputStream()
        fun u8(v: Int) = out.write(v and 0xFF)
        fun u32(v: Int) = out.write(ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putInt(v).array())
        fun u64(v: Long) = out.write(ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN).putLong(v).array())
        fun str(s: String) {
            val b = s.toByteArray(Charsets.UTF_8)
            u8(b.size)
            out.write(b)
        }
        u8(4) // V_RUN = 4
        u8(0) // profile
        u32(1_700_000_000)
        u32(1_700_000_300)
        u8(2) // program_complete
        u8(1) // program_completed
        u8(0) // is_manual
        u32(elapsedSec)
        u32(distMilli)
        u32(vertTenths)
        u32(calsTenths)
        u64(0x12345678L)
        str(id)
        str(programName)
        return out.toByteArray().joinToString("") { "%02x".format(it) }
    }

    @Test
    fun finishedRunWithAnotherWorkoutsName_isNotFiledUnderTheSameShapedEntry() {
        val store = LocalTreadmillStore(tmpDir.newFolder("samefp"))
        store.recordProgramLoaded(steady40)
        store.clearHistoryActive()
        val twin = steady40.copy(name = "Coach Twin")

        store.recordCompletedRun(finished("Coach Twin", 900.0, completed = false), program = twin, lastElapsedSec = 900.0)

        val original = store.getHistory().first { it.program!!.name == steady40.name }
        assertEquals(0.0, original.lastElapsed, 0.01)
        assertEquals(2, store.getHistory().size)
    }
}
