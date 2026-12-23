package com.precor.treadmill.data.sync

import com.precor.treadmill.data.remote.models.ConvertGuestRequest
import com.precor.treadmill.data.remote.models.RunRecord
import java.io.File
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.SocketPolicy
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class SyncEngineTest {
    @get:Rule val tmp = TemporaryFolder()
    private val server = FakeServer()

    @After fun stop() = server.close()

    private fun tablet(dir: File = tmp.newFolder(), box: KeyBox = FakeKeyBox()) = Tablet(dir, server, box)

    @Test
    fun an_approved_scan_adds_the_treadmill_and_sends_everyone() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        val run = t.walk()
        assertEquals(Pause(300_000), t.engine.cycle())
        assertEquals(SyncStatus.NotAdded, t.engine.status.value)
        assertTrue("nothing is sent before the scan", server.requests.isEmpty())

        t.engine.addTreadmill("Kitchen treadmill").join()
        val shown = t.engine.status.value as SyncStatus.Pairing
        assertEquals("7K3M-Q9XZ", shown.code)
        assertEquals(1_000_000 + 600_000, shown.expiresAt)
        assertNull(server.requests.single().auth)
        assertEquals(Pause(3_000), t.engine.cycle())
        assertTrue(t.engine.status.value is SyncStatus.Pairing)

        server.pairingState = "done"
        t.engine.cycle()
        assertEquals(SyncEvent.Done, t.engine.event.value)
        assertEquals(SyncStatus.UpToDate("Home", 1_000_000), t.engine.status.value)
        assertEquals(mapOf(sam to setOf(run)), server.saved)
        assertTrue(server.requests.drop(1).all { it.auth == "Bearer $KEY" })
    }

    @Test
    fun people_who_already_have_a_phone_are_known() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        val alex = t.person("Alex")
        server.states[sam] = "linked"
        t.join()
        assertEquals(setOf(sam), t.engine.linked.value)
        server.states[alex] = "linked"
        t.engine.cycle()
        assertEquals(setOf(sam, alex), t.engine.linked.value)
    }

    @Test
    fun people_left_out_are_said_to_be_and_are_told_why_a_link_failed() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        server.states[sam] = "full"
        t.join()
        assertEquals(setOf(sam), t.engine.leftOut.value)
        server.fault = { if (it.path == "/v1/pairings") MockResponse().setResponseCode(404).setBody("""{"error":"unknown"}""") else null }
        t.engine.linkPhone(sam).join()
        assertEquals(SyncEvent.Failed("the household is full"), t.engine.event.value)
        server.states[sam] = "member"
        server.fault = { null }
        t.engine.cycle()
        assertEquals(emptySet<String>(), t.engine.leftOut.value)
    }

    @Test
    fun a_resend_that_fails_is_tried_again() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        repeat(3) { t.walk() }
        t.join()
        server.saved[sam]!!.clear() // restored from a backup
        server.fault = { if (it.path == "/v1/runs") MockResponse().setResponseCode(500) else null }
        t.engine.cycle()
        assertTrue("${t.engine.status.value}", t.engine.status.value is SyncStatus.Waiting)
        server.fault = { null }
        t.engine.cycle()
        assertEquals(3, server.saved[sam]!!.size)
    }

    @Test
    fun cancelling_just_after_the_phone_approved_keeps_the_treadmill() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.engine.addTreadmill("Kitchen treadmill").join()
        server.pairingState = "done"
        t.engine.cancelPairing().join()
        t.engine.cycle()
        assertTrue("${t.engine.status.value}", t.engine.status.value is SyncStatus.UpToDate)

        // Without a connection there is nobody to ask, so the code is just dropped.
        val u = tablet()
        server.pairingState = "waiting"
        u.engine.addTreadmill("Garage").join()
        server.fault = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AT_START) }
        u.engine.cancelPairing().join()
        assertEquals(SyncStatus.NotAdded, u.engine.status.value)
    }

    @Test
    fun a_new_run_is_sent_once() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        val run = t.walk()
        t.engine.cycle()
        t.engine.cycle()
        assertEquals(listOf(run), server.runPosts().flatMap { it.runIds })
        // Also after a restart.
        Tablet(t.dir, server).engine.cycle()
        assertEquals(1, server.runPosts().size)
    }

    @Test
    fun a_change_to_the_store_wakes_the_loop() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.engine.start()
        while (server.web.requestCount > 0 && server.web.takeRequest(1, TimeUnit.SECONDS) != null) {
            if (server.requests.any { it.path == "/v1/people" }) break
        }
        server.clear()
        t.walk()
        var sent = false
        repeat(20) {
            if (!sent && server.web.takeRequest(1, TimeUnit.SECONDS)?.path == "/v1/runs") sent = true
        }
        assertTrue(sent)
    }

    @Test
    fun a_lost_reply_sends_again_and_settles() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        t.join()
        val run = t.walk()
        server.fault = { r ->
            if (r.path != "/v1/runs") null else {
                server.saved.getOrPut(sam) { linkedSetOf() } += r.runIds
                MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST)
            }
        }
        t.engine.cycle()
        assertEquals(SyncStatus.Waiting("Home", 1, "no internet"), t.engine.status.value)
        server.fault = { null }
        server.clear() // the HTTP client may have tried the lost one more than once
        t.engine.cycle()
        t.engine.cycle()
        assertEquals(setOf(run), server.saved[sam])
        assertTrue(t.engine.status.value is SyncStatus.UpToDate)
        assertEquals(1, server.runPosts().size)
    }

    @Test
    fun nothing_is_sent_while_a_workout_is_running() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.walk()
        t.store.noteSessionStarted()
        t.engine.cycle()
        t.engine.linkPhone(t.store.getProfiles().single().id).join()
        t.engine.leave().join()
        assertTrue(server.requests.isEmpty())
        assertEquals(SyncStatus.Waiting("Home", 1, "after this workout"), t.engine.status.value)
        t.store.noteSessionEnded()
        t.engine.cycle()
        assertEquals(1, server.runPosts().size)
    }

    @Test
    fun a_workout_starting_between_batches_stops_the_upload() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        repeat(150) { t.walk(ended = "2026-12-01T07:%02d:%02dZ".format(it / 60, it % 60)) }
        server.fault = { r -> if (r.path == "/v1/runs") t.store.noteSessionStarted(); null }
        t.engine.cycle()
        assertEquals(listOf(100), server.runPosts().map { it.runIds.size })
        server.fault = { null }
        t.store.noteSessionEnded()
        t.engine.cycle()
        assertEquals(listOf(100, 50), server.runPosts().map { it.runIds.size })
    }

    @Test
    fun runs_go_oldest_first() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        val late = t.walk(ended = "2026-12-20T07:00:00Z")
        val early = t.walk(ended = "2026-12-01T07:00:00Z")
        t.engine.cycle()
        assertEquals(listOf(early, late), server.runPosts().single().runIds)
    }

    @Test
    fun the_guest_is_never_sent() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.store.startGuest()
        val run = t.walk()
        t.engine.cycle()
        assertTrue(server.runPosts().isEmpty())
        val people = server.requests.single().json["people"]!!.jsonArray
        assertEquals(listOf("Sam"), people.map { it.jsonObject["name"]!!.jsonPrimitive.content })

        val alex = t.store.convertGuest(ConvertGuestRequest(name = "Alex")).id
        t.engine.cycle()
        assertEquals(listOf(run), server.saved[alex]!!.toList())
    }

    @Test
    fun only_contract_fields_leave() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.store.recordCompletedRun(
            RunRecord(
                id = "0c7e3f7a-52a4-5b0e-8f5d-1f6f7d1b2c3d", startedAt = "2026-12-23T07:05:00Z",
                endedAt = "2026-12-23T07:30:00.614Z", elapsed = 1500.0, distance = 0.75, vertFeet = 39.6,
                calories = 92.0, endReason = "program_complete", programName = "Easy walk",
                programCompleted = true, isManual = true, transport = "ble_direct",
            ),
        )
        t.engine.cycle()
        val body = server.runPosts().single().json
        assertEquals(setOf("local_id", "runs"), body.keys)
        assertEquals(
            setOf(
                "id", "started_at", "ended_at", "utc_offset_min", "elapsed", "distance", "vert_feet", "calories",
                "end_reason", "program_name", "program_completed", "is_manual",
            ),
            body["runs"]!!.jsonArray.single().jsonObject.keys,
        )
        val people = server.requests.first().json
        assertEquals(setOf("people"), people.keys)
        assertEquals(setOf("local_id", "name"), people["people"]!!.jsonArray.single().jsonObject.keys)
    }

    @Test
    fun a_refused_run_is_not_retried_until_a_restart() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        val bad = t.walk()
        val good = t.walk()
        server.refuse[bad] = "distance"
        t.engine.cycle()
        t.engine.cycle()
        assertEquals(1, server.runPosts().size)
        assertEquals(SyncStatus.Waiting("Home", 1, "refused by the server"), t.engine.status.value)
        Tablet(t.dir, server).engine.cycle()
        assertEquals(listOf(bad), server.runPosts().last().runIds)
        assertTrue(good in server.saved.values.single())
    }

    @Test
    fun removed_and_full_people_get_no_uploads() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        val alex = t.person("Alex")
        t.walk()
        t.join()
        server.states[sam] = "removed"
        server.states[alex] = "full"
        t.walk()
        t.engine.cycle()
        assertTrue(server.runPosts().isEmpty())
    }

    @Test
    fun a_403_for_one_person_does_not_block_the_others() = runBlocking {
        val t = tablet()
        val alex = t.person("Alex")
        t.join()
        val gone = t.walk()
        val sam = t.person("Sam")
        val kept = t.walk()
        server.fault = { r -> if (r.path == "/v1/runs" && alex in r.body) MockResponse().setResponseCode(403).setBody("""{"error":"person_removed"}""") else null }
        t.engine.cycle()
        assertEquals(setOf(kept), server.saved[sam])
        assertFalse(gone in server.saved.values.flatten())
    }

    @Test
    fun a_plain_401_from_a_proxy_changes_nothing() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.walk()
        for (body in listOf("<html>sign in</html>", "", """{"error":"other"}""")) {
            server.fault = { MockResponse().setResponseCode(401).setBody(body) }
            t.engine.cycle()
            assertEquals(body, SyncStatus.Waiting("Home", 1, "server problem"), t.engine.status.value)
        }
        server.fault = { null }
        t.engine.cycle()
        assertEquals(1, server.runPosts().size)
    }

    @Test
    fun removed_stops_sending_and_deletes_nothing() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.walk()
        server.fault = { MockResponse().setResponseCode(401).setBody("""{"error":"removed"}""") }
        t.engine.cycle()
        assertEquals(SyncStatus.Removed, t.engine.status.value)
        server.clear()
        t.engine.cycle()
        assertTrue(server.requests.isEmpty())
        assertEquals(1, t.store.getRuns().size)
        val again = Tablet(t.dir, server)
        again.engine.cycle()
        assertEquals(SyncStatus.Removed, again.engine.status.value)

        // Add again: a new key, and the new treadmill is sent everything.
        server.fault = { null }
        server.saved.clear()
        again.join()
        assertTrue(again.engine.status.value is SyncStatus.UpToDate)
        assertEquals(1, server.saved.values.single().size)
    }

    @Test
    fun a_restored_server_gets_its_runs_back() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        t.join()
        val first = t.walk()
        val second = t.walk()
        t.engine.cycle()
        server.saved[sam]!!.remove(second)
        t.engine.cycle()
        assertEquals(setOf(first, second), server.saved[sam])
        // Only once per app start, however the count looks.
        server.saved[sam]!!.clear()
        server.clear()
        t.engine.cycle()
        assertTrue(server.runPosts().isEmpty())
    }

    @Test
    fun a_killed_pairing_resumes() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.engine.addTreadmill("Kitchen treadmill").join()

        // The app dies, the phone approves, and the first answer is lost.
        val again = Tablet(t.dir, server)
        again.clock += 3_600_000
        server.pairingState = "done"
        server.fault = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        again.engine.cycle()
        assertTrue(again.engine.status.value is SyncStatus.Pairing)
        server.fault = { null }
        again.engine.cycle()
        assertTrue(again.engine.status.value is SyncStatus.UpToDate)
        assertEquals("Bearer $KEY", server.requests.last().auth)
    }

    @Test
    fun an_expired_pairing_goes_back_to_the_start() = runBlocking {
        val t = tablet()
        t.engine.addTreadmill("Kitchen treadmill").join()
        server.pairingState = "expired"
        t.engine.cycle()
        assertEquals(SyncStatus.NotAdded, t.engine.status.value)
        assertEquals(SyncEvent.Expired, t.engine.event.value)
    }

    @Test
    fun cancelling_forgets_the_waiting_key() = runBlocking {
        val t = tablet()
        t.engine.addTreadmill("Kitchen treadmill").join()
        t.engine.cancelPairing().join()
        assertEquals(SyncStatus.NotAdded, t.engine.status.value)
        server.clear()
        t.engine.cycle()
        assertTrue(server.requests.isEmpty())
    }

    @Test
    fun linking_a_phone_uses_the_treadmills_key() = runBlocking {
        val t = tablet()
        val sam = t.person("Sam")
        t.join()
        server.pairingState = "waiting"
        t.engine.linkPhone(sam).join()
        assertTrue((t.engine.status.value as SyncStatus.Pairing).linking)
        // The server must know the person before a phone can claim them.
        assertEquals(listOf("/v1/people", "/v1/pairings"), server.requests.map { it.path })
        assertTrue(server.requests.all { it.auth == "Bearer $KEY" })
        t.engine.cancelPairing().join()
        t.engine.cycle()
        assertTrue(t.engine.status.value is SyncStatus.UpToDate)
    }

    @Test
    fun leaving_tells_the_server_and_keeps_the_runs() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.walk()
        server.fault = { MockResponse().setResponseCode(500) }
        t.engine.leave().join()
        assertEquals(SyncEvent.Failed("server problem"), t.engine.event.value)
        assertTrue(t.engine.status.value !is SyncStatus.NotAdded)
        server.fault = { null }
        t.engine.leave().join()
        assertEquals("DELETE", server.requests.last().method)
        assertEquals(SyncStatus.NotAdded, t.engine.status.value)
        assertEquals(1, t.store.getRuns().size)
    }

    @Test
    fun failures_back_off_and_retry_after_is_obeyed() = runBlocking {
        val t = tablet()
        t.join()
        server.fault = { MockResponse().setResponseCode(503) }
        assertEquals(listOf(5_000L, 10_000L, 20_000L), List(3) { t.engine.cycle().ms })
        repeat(20) { t.engine.cycle() }
        assertEquals(Pause(900_000), t.engine.cycle())
        server.fault = { MockResponse().setResponseCode(429).addHeader("Retry-After", "120").setBody("""{"error":"slow_down"}""") }
        assertEquals(Pause(120_000, fixed = true), t.engine.cycle())
        server.fault = { null }
        assertEquals(Pause(300_000), t.engine.cycle())
    }

    @Test
    fun an_empty_address_makes_no_request() = runBlocking {
        val t = Tablet(tmp.newFolder(), null, baseUrl = "")
        t.person("Sam")
        t.walk()
        t.engine.start()
        t.engine.addTreadmill("Kitchen treadmill").join()
        t.engine.cycle()
        assertEquals(SyncStatus.Off, t.engine.status.value)
        assertEquals(0, server.web.requestCount)
        assertFalse(File(t.dir, "sync").exists())
    }

    @Test
    fun an_unreadable_key_means_add_again_not_a_crash() = runBlocking {
        val box = FakeKeyBox()
        val t = tablet(box = box)
        t.person("Sam")
        t.join()
        box.lost = true
        val again = Tablet(t.dir, server, box)
        again.engine.cycle()
        assertEquals(SyncStatus.NotAdded, again.engine.status.value)
        assertTrue(server.requests.isEmpty())
    }

    @Test
    fun a_corrupt_state_file_is_set_aside_and_the_store_is_untouched() = runBlocking {
        val t = tablet()
        t.person("Sam")
        t.join()
        t.walk()
        File(t.dir, "sync/sync.json").writeText("{half")
        val again = Tablet(t.dir, server)
        again.engine.cycle()
        assertEquals(SyncStatus.NotAdded, again.engine.status.value)
        assertEquals(1, again.store.getRuns().size)
        assertTrue(File(t.dir, "sync").list()!!.any { "unreadable" in it })
    }

    @Test
    fun the_key_is_never_stored_in_the_clear() = runBlocking {
        val t = tablet()
        t.join()
        val text = File(t.dir, "sync/sync.json").readText()
        assertFalse(KEY in text)
        assertFalse(KEY in PairingStarted(key = KEY).toString())
    }
}
