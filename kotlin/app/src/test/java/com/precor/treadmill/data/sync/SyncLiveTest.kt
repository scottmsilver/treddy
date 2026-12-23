package com.precor.treadmill.data.sync

import com.precor.treadmill.data.remote.models.RunRecord
import java.io.File
import java.net.ServerSocket
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.runBlocking
import okhttp3.FormBody
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/**
 * The tablet's real store and engine against the real server, with a pretend Google sign-in.
 * Runs only through `scripts/sync-live-test.sh`, which builds the server first.
 */
class SyncLiveTest {
    @get:Rule val tmp = TemporaryFolder()
    private lateinit var server: RealServer

    @Before fun start() {
        val built = System.getenv("SYNC_LIVE_SERVER")
        assumeTrue("needs the built server", built != null)
        server = RealServer(File(built!!), tmp.newFolder())
    }

    @After fun stop() {
        if (::server.isInitialized) server.close()
    }

    private fun tablet(dir: File = tmp.newFolder(), client: OkHttpClient.Builder = OkHttpClient.Builder()) =
        Tablet(dir, null, baseUrl = server.site, client = client)

    private fun Tablet.code() = (engine.status.value as SyncStatus.Pairing).url.substringAfterLast('/')

    private suspend fun Tablet.addBy(phone: Phone, vararg who: String) {
        engine.addTreadmill("Kitchen treadmill").join()
        engine.cycle()
        val form = who.mapIndexed { i, w -> "person$i" to w } + ("household" to "Home")
        phone.approve(code(), form.toMap())
        engine.cycle()
    }

    /** The store lists newest first, the phone's form in the order the tablet sent them. */
    private fun Tablet.answers(vararg by: Pair<String, String>) =
        store.peopleAndRuns().map { person -> by.toMap().getValue(person.name) }.toTypedArray()

    @Test
    fun a_household_from_scan_to_linked_phone() = runBlocking {
        val sam = Phone(server, OWNER)
        val t = tablet()
        t.person("Sam")
        repeat(3) { t.walk() }
        // 23:30 on the 21st in Los Angeles is already the 22nd in UTC.
        t.walk(ended = "2026-12-22T07:30:00Z", name = "Late walk")
        val alex = t.person("Alex")
        t.walk(name = "Alex's walk")

        t.addBy(sam, *t.answers("Sam" to "me", "Alex" to "new"))
        assertEquals(SyncEvent.Done, t.engine.event.value)
        assertEquals("Home", (t.engine.status.value as SyncStatus.UpToDate).household)
        assertEquals(4, sam.runs().size)
        assertTrue("Mon, Dec 21" in sam.page("/runs").substringBefore("Late walk").takeLast(200))
        val alexsPage = Regex("/runs\\?person=[0-9a-f-]+|/\\?person=[0-9a-f-]+").find(sam.page("/household"))!!.value
        assertTrue("Alex's walk" in sam.page(alexsPage).replace("&#39;", "'"))

        // Alex gets a phone: the runs are theirs, and Sam no longer sees them.
        sam.invite(GUEST)
        t.engine.linkPhone(alex).join()
        val alexsPhone = Phone(server, GUEST)
        alexsPhone.approve(t.code(), emptyMap())
        t.engine.cycle()
        assertTrue(alex in t.engine.linked.value)
        assertEquals(1, alexsPhone.runs().size)
        assertEquals(404, sam.get(alexsPage).code)
        t.walk()
        t.engine.cycle()
        assertEquals(2, alexsPhone.runs().size)

        // Taken out on the website: nothing more is sent, and the tablet keeps everything.
        val remove = Regex("/household/treadmills/remove\\?treadmill=([0-9a-f-]+)").find(sam.page("/household"))!!
        sam.post("/household/treadmills/remove", mapOf("treadmill" to remove.groupValues[1]), sam.page(remove.value))
        t.walk()
        t.engine.cycle()
        assertEquals(SyncStatus.Removed, t.engine.status.value)
        assertEquals(3, t.store.peopleAndRuns().first { it.id == alex }.runs.size)
        assertEquals(2, alexsPhone.runs().size)

        // And back in, with the page's own guess for Alex: the same people, nothing twice.
        t.engine.addTreadmill("Kitchen treadmill").join()
        val samsField = "person${t.store.peopleAndRuns().indexOfFirst { it.name == "Sam" }}"
        sam.approve(t.code(), mapOf(samsField to "me"))
        t.engine.cycle()
        assertEquals(4, sam.runs().size)
        assertEquals(3, alexsPhone.runs().size)
        assertEquals("Sam may not open Alex's runs", 0, Regex("See their runs").findAll(sam.page("/household")).count())
    }

    @Test
    fun a_server_that_dies_mid_upload_loses_and_doubles_nothing() = runBlocking {
        val sam = Phone(server, OWNER)
        val dir = tmp.newFolder()
        tablet(dir).run { person("Sam"); fill(this, 350) }
        var uploads = 0
        val dying = OkHttpClient.Builder().addNetworkInterceptor { chain ->
            val upload = chain.request().url.encodedPath == "/v1/runs"
            val answer = chain.proceed(chain.request())
            // The second batch is saved, but the tablet never hears so.
            if (upload && ++uploads == 2) {
                answer.close()
                server.kill()
                throw java.io.IOException("cut off")
            }
            answer
        }
        val t = tablet(dir, dying)
        t.addBy(sam, "me")
        assertEquals(SyncStatus.Waiting("Home", 250, "no internet"), t.engine.status.value)
        t.engine.cycle()
        assertTrue(t.engine.status.value is SyncStatus.Waiting)
        server.start()
        t.engine.cycle()
        assertTrue(t.engine.status.value is SyncStatus.UpToDate)
        assertEquals(350, sam.runs().size)
    }

    @Test
    fun a_server_restored_from_an_older_backup_gets_its_runs_back() = runBlocking {
        val sam = Phone(server, OWNER)
        val t = tablet()
        t.person("Sam")
        t.walk()
        t.addBy(sam, "me")
        val backup = server.backup()
        repeat(4) { t.walk() }
        t.engine.cycle()
        assertEquals(5, sam.runs().size)

        server.kill()
        server.restore(backup)
        server.start()
        assertEquals(1, sam.runs().size)
        t.engine.cycle()
        assertEquals(5, sam.runs().size)
    }

    @Test
    fun old_short_ids_on_two_tablets_are_different_runs() = runBlocking {
        val sam = Phone(server, OWNER)
        repeat(2) {
            val t = tablet()
            t.person("Sam")
            t.walk(id = "1234")
            t.addBy(sam, "me")
        }
        assertEquals(2, sam.runs().size)
    }

    private fun fill(t: Tablet, count: Int) = repeat(count) {
        t.store.recordCompletedRun(
            RunRecord(id = java.util.UUID.randomUUID().toString(), endedAt = "2026-12-20T18:00:%02dZ".format(it % 60), elapsed = 60.0 + it, distance = 0.1),
        )
    }

    private companion object {
        const val OWNER = "owner@example.com"
        const val GUEST = "guest@example.com"
    }
}

/** The server's own binary and its fake sign-in, on free ports, with a throwaway database. */
private class RealServer(private val built: File, private val dir: File) : AutoCloseable {
    private val port = freePort()
    private val brokerPort = freePort()
    val site = "http://localhost:$port"
    val broker = "http://127.0.0.1:$brokerPort"
    private val database = File(dir, "t.db")
    private val backups = File(dir, "backups")
    private val signIn = run("examples/fake_broker")
    private var process: Process? = null

    init {
        start()
    }

    private fun freePort() = ServerSocket(0).use { it.localPort }

    private fun run(what: String, vararg args: String): Process =
        ProcessBuilder(listOf(File(built, what).path) + args).apply {
            environment() += mapOf(
                "PUBLIC_BASE_URL" to site, "BROKER_URL" to broker, "BROKER_APP_SLUG" to "treddy-sync",
                "BROKER_HANDOFF_SECRET" to "local-only-not-a-real-secret-0000",
                "DB_PATH" to database.path, "BACKUP_DIR" to backups.path,
                "OWNER_EMAIL" to "owner@example.com", "LISTEN_ADDR" to "127.0.0.1:$port",
                "FAKE_EMAILS" to "owner@example.com,guest@example.com",
            )
            redirectErrorStream(true).redirectOutput(File(dir, what.replace('/', '-') + ".log"))
        }.start()

    fun start() {
        process = run("treddy-sync")
        for (p in listOf(port, brokerPort)) {
            val until = System.nanoTime() + TimeUnit.SECONDS.toNanos(10)
            while (runCatching { java.net.Socket("127.0.0.1", p).close() }.isFailure) {
                check(System.nanoTime() < until) { "nothing on port $p" }
                Thread.sleep(20)
            }
        }
    }

    fun kill() {
        process?.destroyForcibly()?.waitFor()
    }

    fun backup(): File {
        check(run("treddy-sync", "backup").waitFor() == 0)
        return File(dir, "kept.db").also { backups.listFiles()!!.single { f -> f.name.endsWith(".db") }.copyTo(it) }
    }

    fun restore(backup: File) {
        listOf("", "-wal", "-shm").forEach { File(database.path + it).delete() }
        backup.copyTo(database)
    }

    override fun close() {
        kill()
        signIn.destroyForcibly().waitFor()
    }
}

/** A phone's browser, signed in at the fake Google. */
private class Phone(private val server: RealServer, private val email: String) {
    class Answer(val code: Int, val body: String, val location: String?)

    private val http = OkHttpClient.Builder().followRedirects(false).build()
    private val cookies = mutableMapOf<String, String>()

    init {
        // The guest has no invite yet, and gets in through the code they scan.
        if (email.startsWith("owner")) check("Hi owner" in open("/auth/start").body)
    }

    private fun send(url: String, form: Map<String, String>?): Answer {
        val request = Request.Builder().url(url)
        if (url.startsWith(server.site)) {
            request.header("Cookie", cookies.entries.joinToString("; ") { "${it.key}=${it.value}" })
            request.header("Origin", server.site)
        }
        if (form != null) request.post(FormBody.Builder().apply { form.forEach { (k, v) -> add(k, v) } }.build())
        return http.newCall(request.build()).execute().use { r ->
            r.headers("Set-Cookie").forEach { line ->
                val (name, value) = line.substringBefore(';').split('=', limit = 2)
                if ("Max-Age=0" in line) cookies -= name else cookies[name] = value
            }
            Answer(r.code, r.body!!.string(), r.header("Location")?.let { url.toHttpUrl().resolve(it).toString() })
        }
    }

    /** Follows every redirect, choosing this phone's account at the sign-in and saying yes to the welcome. */
    private fun follow(first: Answer): Answer {
        var at = first
        repeat(12) {
            val to = at.location ?: return at
            at = send(to, null)
            if (to.startsWith(server.broker) && at.location == null) {
                val link = Regex("href='([^']*as=$email)'").find(at.body)!!.groupValues[1]
                at = send(server.broker + link.replace("&amp;", "&"), null)
            } else if (to.endsWith("/welcome")) {
                at = send(to, mapOf("csrf" to csrf(at.body), "name" to email.substringBefore('@')))
            }
        }
        error("too many redirects")
    }

    private fun open(path: String) = follow(send(server.site + path, null))
    private fun csrf(page: String) = Regex("name=\"csrf\" value=\"([^\"]+)\"").find(page)!!.groupValues[1]

    fun get(path: String): Answer = send(server.site + path, null)
    fun page(path: String): String = open(path).also { check(it.code == 200) { "$path: ${it.code}" } }.body

    fun post(path: String, form: Map<String, String>, from: String) {
        val answer = send(server.site + path, form + ("csrf" to csrf(from)))
        check(answer.code == 303) { "$path: ${answer.code} ${answer.body}" }
    }

    /** [form] over what the page has already filled in. */
    fun approve(code: String, form: Map<String, String>) {
        val page = page("/link/$code")
        val guesses = Regex("(?s)name=\"(person\\d+)\".*?value=\"([^\"]+)\" selected").findAll(page)
        post("/link/$code", guesses.associate { it.groupValues[1] to it.groupValues[2] } + form, page)
    }

    fun invite(email: String) = post("/admin/invites", mapOf("email" to email), page("/admin"))

    /** Every run this account can page through, by id. */
    fun runs(): Set<String> {
        val seen = mutableListOf<String>()
        var next: String? = "/runs?short=1"
        while (next != null) {
            val page = page(next)
            Regex("href=\"/runs/([0-9a-f-]{36})").findAll(page).forEach { seen += it.groupValues[1] }
            next = Regex("href=\"([^\"]+)\">Older runs").find(page)?.groupValues?.get(1)?.replace("&#38;", "&")
        }
        check(seen.size == seen.toSet().size) { "a run is listed twice" }
        return seen.toSet()
    }
}
