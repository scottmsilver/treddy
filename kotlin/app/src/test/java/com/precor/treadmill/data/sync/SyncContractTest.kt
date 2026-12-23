package com.precor.treadmill.data.sync

import com.precor.treadmill.data.remote.models.RunRecord
import com.precor.treadmill.di.AppJson
import java.io.File
import java.time.ZoneId
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

class SyncContractTest {
    // Unit tests run in kotlin/app.
    private val contract = AppJson.parseToJsonElement(File("../../docs/sync/device-api.json").readText()).jsonObject
    private val la = ZoneId.of("America/Los_Angeles")
    private val install = "7f6d1c1e-9d7a-4a57-9f59-2f3a8f8f2b10"

    /** A null and a missing field are the same thing on this wire. */
    private fun JsonElement.withoutNulls(): JsonElement = when (this) {
        is JsonObject -> JsonObject(filterValues { it !is JsonNull }.mapValues { it.value.withoutNulls() })
        is JsonArray -> JsonArray(map { it.withoutNulls() })
        else -> this
    }

    private fun example(name: String) = contract[name]!!.jsonObject

    @Test
    fun every_contract_example_is_accepted() {
        val web = MockWebServer()
        web.start()
        val api = SyncApi(web.url("/"), OkHttpClient())

        fun <T> call(name: String, run: () -> T): T {
            val e = example(name)
            val status = e["status"]!!.jsonPrimitive.content.toInt()
            web.enqueue(MockResponse().setResponseCode(status).setBody(e["get"]?.toString().orEmpty()))
            val result = run()
            val request = web.takeRequest()
            val (method, path) = e["call"]!!.jsonPrimitive.content.split(' ')
            assertEquals(name, method, request.method)
            val id = e["get"]?.jsonObject?.get("id")?.jsonPrimitive?.content ?: "p1"
            assertEquals(name, path.replace("{id}", "p1"), request.path!!.replace(id, "p1"))
            val body = request.body.readUtf8()
            val send = e["send"]
            if (send != null) assertEquals(name, send.withoutNulls(), AppJson.parseToJsonElement(body)) else assertEquals("", body)
            return result
        }

        val treadmill = AppJson.decodeFromString<TreadmillPairing>(example("start_treadmill")["send"].toString())
        val started = call("start_treadmill") { api.startTreadmill(treadmill.name, treadmill.people) }
        assertEquals(example("start_treadmill")["get"]!!.jsonObject["key"]!!.jsonPrimitive.content, started.key)
        assertEquals(listOf("101", "010", "101"), started.qr)

        val phone = AppJson.decodeFromString<PhonePairing>(example("start_phone")["send"].toString())
        assertEquals("2C4E-6G8J", call("start_phone") { api.startPhone("k", phone.localId) }.code)
        assertEquals("waiting", call("poll") { api.poll("k", "p1") }.state)

        val people = AppJson.decodeFromString<People>(example("people")["send"].toString())
        val reply = call("people") { api.putPeople("k", people.people) }
        assertEquals("Home", reply.household)
        assertEquals(listOf("linked" to 12, "member" to 0), reply.people.map { it.state to it.runs })

        val runs = AppJson.decodeFromString<Runs>(example("runs")["send"].toString())
        val answered = call("runs") { api.postRuns("k", runs.localId, runs.runs) }
        assertEquals(1, answered.saved.size)
        assertEquals("distance", answered.refused.single().reason)

        call("leave") { api.leave("k") }

        for (error in contract["errors"]!!.jsonArray.map { it.jsonObject }) {
            val status = error["status"]!!.jsonPrimitive.content.toInt()
            web.enqueue(MockResponse().setResponseCode(status).setBody(error["get"].toString()))
            val failure = runCatching { api.leave("k") }.exceptionOrNull() as SyncFailure
            assertEquals(status to error["get"]!!.jsonObject["error"]!!.jsonPrimitive.content, failure.code to failure.word)
            web.takeRequest()
        }
        web.shutdown()
    }

    @Test
    fun a_run_keeps_a_uuid_and_the_walkers_day() {
        val id = "0c7e3f7a-52a4-5b0e-8f5d-1f6f7d1b2c3d"
        val winter = wireRun("a", RunRecord(id = id, endedAt = "2026-12-23T07:30:00.614Z"), la, install)
        assertEquals(id, winter.id)
        assertEquals("2026-12-23T07:30:00.614Z", winter.endedAt)
        assertEquals(-480, winter.utcOffsetMin)
        assertEquals(-420, wireRun("a", RunRecord(id = id, endedAt = "2026-07-01T07:30:00Z"), la, install).utcOffsetMin)
        // A run stored without a zone was the tablet's local time.
        assertEquals("2026-12-23T07:30:00Z", wireRun("a", RunRecord(id = id, endedAt = "2026-12-22T23:30:00"), la, install).endedAt)
    }

    @Test
    fun old_short_ids_from_two_tablets_stay_different() {
        fun id(person: String, run: RunRecord, install: String) = wireRun(person, run, la, install).id
        val old = RunRecord(id = "1", endedAt = "2026-12-01T07:00:00Z")
        val here = id("a", old, install)
        assertEquals(here, java.util.UUID.fromString(here).toString())
        assertEquals("the same every time", here, id("a", old, install))
        assertNotEquals(here, id("a", old, "11111111-2222-4333-8444-555555555555"))
        assertNotEquals(here, id("b", old, install))
        assertNotEquals(id("a", RunRecord(endedAt = "2026-12-01T07:00:00Z"), install), id("a", RunRecord(endedAt = "2026-12-02T07:00:00Z"), install))
    }

    @Test
    fun numbers_that_json_cannot_hold_are_left_for_the_server_to_refuse() {
        val run = wireRun("a", RunRecord(distance = Double.NaN, elapsed = Double.POSITIVE_INFINITY), la, install)
        assertEquals(-1.0 to -1.0, run.distance to run.elapsed)
        AppJson.encodeToString(run)
    }
}
