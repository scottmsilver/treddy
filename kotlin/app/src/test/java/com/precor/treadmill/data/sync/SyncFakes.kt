package com.precor.treadmill.data.sync

import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.models.CreateProfileRequest
import com.precor.treadmill.data.remote.models.RunRecord
import com.precor.treadmill.di.AppJson
import java.io.File
import java.time.ZoneId
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest

/** Reverses the bytes behind a marker, so a key in the clear would show up in a test. */
class FakeKeyBox(var lost: Boolean = false) : KeyBox {
    override fun seal(b: ByteArray) = byteArrayOf(7) + b.reversedArray()
    override fun open(b: ByteArray) = if (lost || b.firstOrNull() != 7.toByte()) null else b.drop(1).reversed().toByteArray()
}

const val KEY = "tsd_AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"

data class Sent(val method: String, val path: String, val auth: String?, val body: String) {
    val json: JsonObject get() = AppJson.parseToJsonElement(body).jsonObject
    val runIds get() = json["runs"]!!.jsonArray.map { it.jsonObject["id"]!!.jsonPrimitive.content }
}

/** A server scripted after the contract: it keeps the runs it is sent. */
class FakeServer : AutoCloseable {
    val web = MockWebServer()
    val requests = mutableListOf<Sent>()
    val saved = linkedMapOf<String, MutableSet<String>>()
    val refuse = mutableMapOf<String, String>()
    val states = mutableMapOf<String, String>()
    var pairingState = "waiting"

    /** Answers instead of the script, when it returns something. */
    var fault: (Sent) -> MockResponse? = { null }

    init {
        web.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = synchronized(this@FakeServer) {
                val sent = Sent(request.method!!, request.path!!, request.getHeader("Authorization"), request.body.readUtf8())
                requests += sent
                fault(sent) ?: answer(sent)
            }
        }
        web.start()
    }

    private fun reply(body: String, code: Int = 200) = MockResponse().setResponseCode(code).setBody(body)

    private fun answer(r: Sent): MockResponse = when {
        r.path == "/v1/pairings" -> {
            val key = if ("\"treadmill\"" in r.body) "\"key\":\"$KEY\"," else ""
            reply("""{"id":"p1",$key"code":"7K3M-Q9XZ","url":"https://sync.example/link/7K3MQ9XZ","qr":["101","010","101"],"expires_in":600,"poll_every":3,"new_field":1}""", 201)
        }
        r.path == "/v1/pairings/p1" -> reply("""{"state":"$pairingState"}""")
        r.path == "/v1/people" -> {
            val people = r.json["people"]!!.jsonArray.map { it.jsonObject["local_id"]!!.jsonPrimitive.content }
            val list = people.joinToString(",") {
                """{"local_id":"$it","state":"${states[it] ?: "member"}","runs":${saved[it]?.size ?: 0}}"""
            }
            reply("""{"household":"Home","treadmill":"Kitchen treadmill","people":[$list]}""")
        }
        r.path == "/v1/runs" -> {
            val person = r.json["local_id"]!!.jsonPrimitive.content
            val (bad, good) = r.runIds.partition { it in refuse }
            saved.getOrPut(person) { linkedSetOf() } += good
            val s = good.joinToString(",") { "\"$it\"" }
            val b = bad.joinToString(",") { """{"id":"$it","reason":"${refuse[it]}"}""" }
            reply("""{"saved":[$s],"refused":[$b]}""")
        }
        r.path == "/v1/treadmill" -> MockResponse().setResponseCode(204)
        else -> reply("""{"error":"unknown"}""", 404)
    }

    @Synchronized fun runPosts() = requests.filter { it.path == "/v1/runs" }
    @Synchronized fun clear() = requests.clear()

    override fun close() = web.shutdown()
}

/** A tablet: its store and engine over [dir], talking to [server]. A second one is an app restart. */
class Tablet(
    val dir: File,
    val server: FakeServer?,
    val box: KeyBox = FakeKeyBox(),
    var clock: Long = 1_000_000,
    val baseUrl: String = server!!.web.url("/").toString(),
    client: OkHttpClient.Builder = OkHttpClient.Builder(),
) {
    val store = LocalTreadmillStore(dir)
    val engine = SyncEngine(
        store = store,
        filesDir = dir,
        keyBox = box,
        baseUrl = baseUrl,
        client = client.callTimeout(5, TimeUnit.SECONDS).build(),
        scope = CoroutineScope(SupervisorJob() + Dispatchers.Default),
        now = { clock },
        zone = { ZoneId.of("America/Los_Angeles") },
        wait = {},
        random = { 0.0 },
    )

    fun person(name: String): String = store.createProfile(CreateProfileRequest(name = name)).id.also { store.selectProfile(it) }

    fun walk(id: String = java.util.UUID.randomUUID().toString(), ended: String = "2026-12-23T07:30:00Z", name: String? = "Easy walk"): String {
        store.recordCompletedRun(RunRecord(id = id, endedAt = ended, elapsed = 600.0, distance = 0.5, programName = name))
        store.noteRunAcknowledged()
        return id
    }

    /** Adds the treadmill to a household: asks, the phone approves, one poll. */
    suspend fun join() {
        engine.addTreadmill("Kitchen treadmill").join()
        server!!.pairingState = "done"
        engine.cycle()
        server.clear()
    }
}
