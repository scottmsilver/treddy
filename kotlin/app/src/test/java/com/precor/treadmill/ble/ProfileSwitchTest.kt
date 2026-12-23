package com.precor.treadmill.ble

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.WorkoutSessionNotes
import com.precor.treadmill.data.remote.models.*
import com.precor.treadmill.ui.components.ProgramBrowserCache
import com.precor.treadmill.ui.components.loadLists
import com.precor.treadmill.ui.screens.profiles.endingWorkoutAllows
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** Changing who is walking: what the board is told, and what must not follow to the next person. */
class ProfileSwitchTest {
    @get:Rule val tmp = TemporaryFolder()

    private class Board : GattPort {
        override val connected = MutableStateFlow(true)
        override val notifications = MutableSharedFlow<GattNotification>(replay = 1)
        override val transportLabel = "switch_test"
        /** Weight and vest, as the board got them. */
        val metrics = CopyOnWriteArrayList<Pair<Int, Int>>()
        @Volatile var beforeMetrics: suspend () -> Unit = {}
        override fun connect() {}
        override fun disconnect() {}
        override suspend fun read(charId: Int, priority: GattPriority) = ByteArray(0)
        override suspend fun write(
            charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?,
        ) {
            if (charId == TreddyBleProtocol.CHAR_ID_CMD_CONTROL &&
                (payload[1].toInt() and 0xFF) == TreddyBleProtocol.ControlOp.SET_USER_METRICS.code
            ) {
                beforeMetrics()
                val b = ByteBuffer.wrap(payload, 2, 4).order(ByteOrder.LITTLE_ENDIAN)
                metrics += b.short.toInt() to b.short.toInt()
            }
        }
    }

    private val board = Board()
    private val notes = WorkoutSessionNotes()
    private lateinit var store: LocalTreadmillStore
    private lateinit var api: BleTreadmillApi
    private lateinit var viewModel: TreadmillViewModel

    private fun test(block: suspend CoroutineScope.() -> Unit) = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            store = LocalTreadmillStore(tmp.newFolder())
            api = BleTreadmillApi(BleTreadmillEngine(board, store, scope = scope, heartbeatIntervalMs = 60_000L), store)
            val prefs = PreferenceDataStoreFactory.create(scope = scope) { File(tmp.root, "p.preferences_pb") }
            viewModel = TreadmillViewModel(
                api, ServerPreferences(prefs), timelineState = ActiveRunTimelineState(), workoutSessionNotes = notes, scope = scope,
            )
            block()
        } finally {
            scope.cancel()
        }
    }

    private fun add(name: String, weight: Double? = null) =
        store.createProfile(CreateProfileRequest(name = name, weightLbs = weight)).id

    private suspend fun done(call: (() -> Unit, (String) -> Unit) -> Unit) {
        val result = CompletableDeferred<String?>()
        call({ result.complete(null) }, { result.complete(it) })
        assertEquals(null, withTimeout(5_000) { result.await() })
    }

    @Test fun theNextPersonDoesNotGetTheLastOnesNotes() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        store.selectProfile(sam)
        notes.recordUserNote("my left knee hurts today")
        done { ok, err -> viewModel.selectProfile(alex, ok, err) }
        assertEquals("", notes.formattedContextBlock().orEmpty())

        notes.recordUserNote("my right hip hurts today")
        done { ok, err -> viewModel.startGuest(ok, err) }
        assertEquals("", notes.formattedContextBlock().orEmpty())
    }

    @Test fun pickingYourselfAgainMidWorkoutKeepsYourNotes() = test {
        val sam = add("Sam")
        store.selectProfile(sam)
        // Until the screens have caught up with Sam, notes still belong to whoever was there before.
        withTimeout(5_000) { viewModel.activeProfile.first { it?.id == sam } }
        store.noteSessionStarted()
        notes.recordUserNote("my left knee hurts today")
        done { ok, err -> viewModel.selectProfile(sam, ok, err) }
        assertTrue("knee" in notes.formattedContextBlock().orEmpty())
    }

    @Test fun theNewPersonIsShownBeforeTheLobbyOpens() = test {
        val sam = add("Sam")
        var shown: String? = null
        done { ok, err -> viewModel.selectProfile(sam, { shown = viewModel.activeProfile.value?.name; ok() }, err) }
        assertEquals("Sam", shown)
        var guest = false
        done { ok, err -> viewModel.startGuest({ guest = viewModel.guestMode.value; ok() }, err) }
        assertTrue(guest)
    }

    @Test fun peopleOnScreenFollowTheStore() = test {
        val sam = add("Sam")
        withTimeout(5_000) { viewModel.profiles.first { it.map { p -> p.name } == listOf("Sam") } }
        store.selectProfile(sam)
        store.updateProfile(sam, UpdateProfileRequest(name = "Samantha"))
        withTimeout(5_000) { viewModel.activeProfile.first { it?.name == "Samantha" } }
    }

    @Test fun listsLoadedWhileThePersonChangedAreDropped() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        store.selectProfile(sam)
        assertEquals(emptyList<HistoryEntry>(), loadLists(api, sam)?.history)
        val switching = object : TreadmillApi by api {
            override suspend fun getHistory() = api.getHistory().also { store.selectProfile(alex) }
        }
        assertEquals(null, loadLists(switching, sam))
        assertEquals(null, loadLists(api, sam))
    }

    @Test fun nothingOfTheLastPersonsIsLeftWhenTheNextOneAppears() = test {
        val sam = add("Sam")
        store.selectProfile(sam)
        withTimeout(5_000) { viewModel.activeProfile.first { it?.id == sam } }
        // Still sending the new weight to the treadmill when the screens already show the guest.
        val sending = CompletableDeferred<Unit>()
        board.beforeMetrics = { sending.await() }
        ProgramBrowserCache.put("guest", ProgramBrowserCache.Snapshot(workouts = listOf(SavedWorkout(id = "w", name = "Last guest's"))))
        notes.recordUserNote("my left knee hurts today")
        viewModel.startGuest()
        withTimeout(5_000) { viewModel.guestMode.first { it } }
        val seen = ProgramBrowserCache.get("guest").workouts to notes.formattedContextBlock().orEmpty()
        sending.complete(Unit)
        assertEquals(emptyList<SavedWorkout>() to "", seen)
    }

    @Test fun listsReadAcrossTwoSwitchesAreDropped() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        store.selectProfile(sam)
        val thereAndBack = object : TreadmillApi by api {
            override suspend fun getHistory(): List<HistoryEntry> {
                store.selectProfile(alex)
                return api.getHistory().also { store.selectProfile(sam) }
            }
        }
        assertEquals(null, loadLists(thereAndBack, sam))
    }

    @Test fun switchingSendsTheNewWeight_andGuestSendsGuestDefaults() = test {
        val sam = add("Sam", 201.0)
        assertTrue(api.selectProfile(SelectProfileRequest(sam)).ok)
        assertTrue(api.startGuest().ok)
        val kim = api.convertGuest(ConvertGuestRequest(name = "Kim", weightLbs = 130.0))
        assertEquals(listOf(201 to 0, 154 to 0, 130 to 0), board.metrics)
        assertTrue(api.deleteProfile(kim.id).ok)
        assertEquals("the board follows whoever is active after a delete", 201 to 0, board.metrics.last())
    }

    @Test fun awaitSessionEnd_waitsForTheRunToBeStored() = test {
        val api: TreadmillApi = api
        val sam = add("Sam")
        store.selectProfile(sam)
        store.noteSessionStarted()
        assertFalse(api.awaitSessionEnd(timeoutMs = 50))
        val ended = async(Dispatchers.IO) { api.awaitSessionEnd() }
        store.noteSessionEnded()
        delay(100)
        assertFalse(ended.isCompleted)
        store.recordCompletedRun(RunRecord(id = "r", elapsed = 10.0))
        assertTrue(ended.await())
        assertTrue(store.selectProfile(add("Alex")).ok)
    }

    @Test fun aRefusalMidWorkoutOffersToEndIt() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        store.selectProfile(sam)
        store.noteSessionStarted()
        assertTrue(endingWorkoutAllows(store.selectProfile(alex).error!!))
        assertTrue(endingWorkoutAllows(store.startGuest().error!!))
        assertFalse(endingWorkoutAllows(store.selectProfile("nobody").error!!))
    }

    @Test fun awaitSessionEnd_doesNotWaitWhenTheLinkIsDown() = test {
        store.selectProfile(add("Sam"))
        store.noteSessionStarted()
        store.noteLinkLost()
        board.connected.value = false
        assertTrue(withTimeout(1_000) { api.awaitSessionEnd() })
    }
}
