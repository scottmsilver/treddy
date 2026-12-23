package com.precor.treadmill.data.sync

import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.local.LocalTreadmillStore.PersonRuns
import java.io.File
import java.io.IOException
import java.time.ZoneId
import kotlin.math.min
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.drop
import kotlinx.coroutines.flow.emptyFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient

sealed interface SyncStatus {
    /** No server address was built in: no household screens and no requests. */
    data object Off : SyncStatus
    data object NotAdded : SyncStatus
    data class Pairing(val code: String, val url: String, val qr: List<String>, val expiresAt: Long, val linking: Boolean) : SyncStatus
    data class UpToDate(val household: String, val at: Long?) : SyncStatus
    data class Waiting(val household: String, val runs: Int, val reason: String) : SyncStatus
    data object Removed : SyncStatus
}

/** How the last thing the walker asked for turned out. */
sealed interface SyncEvent {
    data object Done : SyncEvent
    data object Expired : SyncEvent
    data class Failed(val reason: String) : SyncEvent
}

/** How long to sleep before the next cycle; a [fixed] one isn't cut short. */
data class Pause(val ms: Long, val fixed: Boolean = false)

private const val IDLE_MS = 5 * 60_000L
private const val SETTLE_MS = 2_000L
private const val FIRST_RETRY_MS = 5_000L
private const val LAST_RETRY_MS = 15 * 60_000L
/** Someone is standing there waiting for a QR code to be taken. */
private const val PAIRING_RETRY_MS = 30_000L
private const val BATCH = 100
private const val NAME_LIMIT = 40
private const val AFTER_WORKOUT = "after this workout"

/**
 * Sends the tablet's people and their new runs to the household's server, in the background.
 * Nothing is sent while a workout is on, and nothing here ever stops the app: the store on the
 * tablet stays the only thing that matters.
 */
class SyncEngine(
    private val store: LocalTreadmillStore,
    filesDir: File,
    keyBox: KeyBox,
    baseUrl: String,
    client: OkHttpClient,
    private val scope: CoroutineScope,
    private val network: Flow<Unit> = emptyFlow(),
    private val now: () -> Long = System::currentTimeMillis,
    private val zone: () -> ZoneId = ZoneId::systemDefault,
    private val wait: suspend (Long) -> Unit = { delay(it) },
    private val random: () -> Double = Math::random,
) {
    private val api = baseUrl.toHttpUrlOrNull()?.let { SyncApi(it, client) }
    private val state = SyncState(filesDir, keyBox)

    private val _status = MutableStateFlow<SyncStatus>(if (api == null) SyncStatus.Off else SyncStatus.NotAdded)
    val status: StateFlow<SyncStatus> = _status
    private val _event = MutableStateFlow<SyncEvent?>(null)
    val event: StateFlow<SyncEvent?> = _event

    private val _linked = MutableStateFlow(emptySet<String>())

    /** People on the tablet who already have a phone, as of the last answer. */
    val linked: StateFlow<Set<String>> = _linked

    private val _leftOut = MutableStateFlow(emptySet<String>())

    /** People the household doesn't take runs for, as of the last answer. */
    val leftOut: StateFlow<Set<String>> = _leftOut

    /** One cycle or request at a time. Never the store's lock: it is only asked for copies. */
    private val mutex = Mutex()
    private val poke = Channel<Unit>(Channel.CONFLATED)

    private var loaded = false
    private var failures = 0
    private var reason = ""
    private var lastSent: Long? = null

    // Until the app restarts.
    private val refused = mutableSetOf<Pair<String, String>>()
    private val resent = mutableSetOf<String>()

    fun start() {
        if (api == null) return
        scope.launch {
            while (true) {
                val pause = cycle()
                if (pause.fixed) wait(pause.ms) else withTimeoutOrNull(pause.ms) { poke.receive() }
            }
        }
        scope.launch { store.revision.drop(1).collectLatest { wait(SETTLE_MS); poke.trySend(Unit) } }
        scope.launch { store.sessionLive.drop(1).collect { live -> if (!live) poke.trySend(Unit) else mutex.withLock { if (loaded) publish() } } }
        scope.launch {
            network.collect {
                mutex.withLock { failures = 0 }
                poke.trySend(Unit)
            }
        }
    }

    /** One round: ask about a waiting QR code, or send what is new. */
    suspend fun cycle(): Pause = mutex.withLock {
        if (api == null) return Pause(IDLE_MS)
        try {
            load()
            work(api)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            failed(e)
        }
    }

    fun addTreadmill(name: String): Job = act { api ->
        check(!store.sessionLive.value) { AFTER_WORKOUT }
        val started = api.startTreadmill(name.trim().take(NAME_LIMIT), people(store.peopleAndRuns()))
        val key = started.key ?: throw IOException("no key")
        // A new key is a new treadmill to the server, so it is sent everything.
        state.save(SyncDoc(key = state.seal(key), pairing = pending(started, linking = false)))
    }

    fun linkPhone(localId: String): Job = act { api ->
        check(!store.sessionLive.value) { AFTER_WORKOUT }
        val key = state.key() ?: return@act
        // The server must know the person before a phone can say it is them.
        api.putPeople(key, people(store.peopleAndRuns()))
        state.save(state.doc.copy(pairing = pending(api.startPhone(key, localId), linking = true)))
    }

    fun cancelPairing(): Job = act { api ->
        val pairing = state.doc.pairing ?: return@act
        // The phone may have just said yes. Then the treadmill is in, and dropping its key would
        // leave a copy of it online that nothing here knows about.
        val approved = !pairing.linking &&
            runCatching { api.poll(checkNotNull(state.key()), pairing.id).state == "done" }.getOrDefault(false)
        if (approved) state.save(state.doc.copy(pairing = null)) else cancel(pairing)
    }

    fun leave(): Job = act { api ->
        check(!store.sessionLive.value) { AFTER_WORKOUT }
        state.key()?.let { key ->
            try {
                api.leave(key)
            } catch (e: SyncFailure) {
                if (!e.takenBack) throw e
            }
        }
        state.save(SyncDoc())
    }

    /** Something the walker asked for: a failure is reported, not retried. */
    private fun act(block: suspend (SyncApi) -> Unit): Job {
        _event.value = null // at once: the screen that asked mustn't see the last answer
        return scope.launch { run(block) }
    }

    private suspend fun run(block: suspend (SyncApi) -> Unit) {
        mutex.withLock {
            val api = api ?: return@withLock
            try {
                load()
                block(api)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (e is SyncFailure && e.takenBack) removed() else _event.value = SyncEvent.Failed(why(e))
            }
            publish()
        }
        poke.trySend(Unit)
    }

    private fun load() {
        if (loaded) return
        state.load()
        loaded = true
        // Without its key the treadmill is just not added; adding it again replaces the file.
        if (state.doc.key.isNotEmpty() && state.key() == null) state.forget()
    }

    private fun work(api: SyncApi): Pause {
        if (store.sessionLive.value) return idle(AFTER_WORKOUT)
        val pairing = state.doc.pairing
        var done = false
        if (pairing != null) {
            val answer = try {
                api.poll(checkNotNull(state.key()), pairing.id).state
            } catch (e: SyncFailure) {
                // The server no longer knows this pairing.
                if (e.code == 404 || (e.takenBack && !pairing.linking)) "expired" else throw e
            }
            when (answer) {
                "done" -> {
                    state.save(state.doc.copy(pairing = null))
                    done = true
                }
                "expired" -> {
                    cancel(pairing)
                    _event.value = SyncEvent.Expired
                }
                else -> {
                    failures = 0
                    publish()
                    return Pause(pairing.pollEvery.coerceIn(1, 30) * 1_000)
                }
            }
        }
        try {
            state.key()?.let { send(api, it) }
        } finally {
            // After the first upload, so the household has a name to show.
            if (done) _event.value = SyncEvent.Done
        }
        failures = 0
        return idle("")
    }

    private fun cancel(pairing: PendingPairing) {
        state.save(state.doc.copy(pairing = null, key = if (pairing.linking) state.doc.key else ""))
    }

    private fun send(api: SyncApi, key: String) {
        val install = store.installId
        val zone = zone()
        val everyone = store.peopleAndRuns()
        if (store.sessionLive.value) return
        val reply = api.putPeople(key, people(everyone))
        state.save(state.doc.copy(household = reply.household, treadmill = reply.treadmill))
        _linked.value = reply.people.filter { it.state == "linked" }.map { it.localId }.toSet()
        _leftOut.value = reply.people.filter { it.state == "removed" || it.state == "full" }.map { it.localId }.toSet()
        val held = reply.people.associate { it.localId to it.runs }
        for (person in everyone) {
            val id = person.id
            if (id in leftOut.value) continue
            var sent = state.doc.sent[id].orEmpty()
            // A server restored from a backup holds fewer than it once saved.
            if (held[id]?.let { it < sent.size } == true && resent.add(id)) {
                sent = emptySet()
                state.save(state.doc.copy(sent = state.doc.sent - id)) // so a failure below doesn't forget it
            }
            val pending = person.runs
                .sortedBy { instantOf(it.endedAt ?: it.startedAt, zone) }
                .map { wireRun(id, it, zone, install) }
                .filter { it.id !in sent && (id to it.id) !in refused }
            for (batch in pending.chunked(BATCH)) {
                if (store.sessionLive.value) return
                val answer = try {
                    api.postRuns(key, id, batch)
                } catch (e: SyncFailure) {
                    if (e.code != 403 || e.word != "person_removed") throw e
                    _leftOut.value += id
                    break
                }
                val ids = batch.map { it.id }.toSet()
                sent = sent + answer.saved.filter { it in ids }
                refused += answer.refused.filter { it.id in ids }.map { id to it.id }
                state.save(state.doc.copy(sent = state.doc.sent + (id to sent)))
            }
        }
        lastSent = now()
    }

    private fun idle(why: String): Pause {
        reason = why
        publish()
        return Pause(IDLE_MS)
    }

    private fun failed(e: Exception): Pause {
        warn(e)
        if (e is SyncFailure && e.takenBack) {
            runCatching { removed() }
            publish()
            return Pause(IDLE_MS)
        }
        reason = why(e)
        failures++
        publish()
        (e as? SyncFailure)?.retryAfterSec?.let { return Pause(it.coerceAtLeast(1) * 1_000, fixed = true) }
        val cap = if (state.doc.pairing != null) PAIRING_RETRY_MS else LAST_RETRY_MS
        val doubled = FIRST_RETRY_MS shl (failures - 1).coerceAtMost(20)
        return Pause((min(doubled, cap) * (1 - 0.2 * random())).toLong())
    }

    /** Taken out of the household: stop sending. Everything on the tablet stays. */
    private fun removed() {
        state.save(state.doc.copy(removed = true, key = "", pairing = null))
    }

    private val SyncFailure.takenBack get() = code == 401 && word == "removed"

    private fun why(e: Exception): String = when {
        e is SyncFailure && e.code == 429 -> "server busy"
        e is SyncFailure && e.word == "already_linked" -> "already linked to a phone"
        e is SyncFailure && e.code == 404 && e.word == "unknown" -> "the household is full"
        e is SyncFailure -> "server problem"
        e is IOException -> "no internet"
        e.message == AFTER_WORKOUT -> AFTER_WORKOUT
        else -> "something went wrong"
    }

    /** The kind of failure only: never a message that could hold the key, a name or an address. */
    private fun warn(e: Exception) {
        runCatching { android.util.Log.w("SyncEngine", "${e.javaClass.simpleName} ${(e as? SyncFailure)?.code ?: ""}") }
    }

    private fun people(everyone: List<PersonRuns>) = everyone.map { WirePerson(it.id, it.name) }

    private fun pending(started: PairingStarted, linking: Boolean) = PendingPairing(
        id = started.id,
        code = started.code,
        url = started.url,
        qr = started.qr,
        expiresAt = now() + started.expiresIn * 1_000,
        pollEvery = started.pollEvery,
        linking = linking,
    )

    private fun publish() {
        val doc = state.doc
        val pairing = doc.pairing
        _status.value = when {
            api == null -> SyncStatus.Off
            pairing != null -> SyncStatus.Pairing(pairing.code, pairing.url, pairing.qr, pairing.expiresAt, pairing.linking)
            doc.removed -> SyncStatus.Removed
            doc.key.isEmpty() -> SyncStatus.NotAdded
            else -> sendingStatus(doc)
        }
    }

    private fun sendingStatus(doc: SyncDoc): SyncStatus {
        val install = store.installId
        val zone = zone()
        var waiting = 0
        var turnedDown = 0
        for (person in store.peopleAndRuns()) {
            if (person.id in leftOut.value) continue
            val sent = doc.sent[person.id].orEmpty()
            for (run in person.runs) {
                val id = wireRun(person.id, run, zone, install).id
                if (id in sent) continue
                waiting++
                if ((person.id to id) in refused) turnedDown++
            }
        }
        return if (waiting == 0) {
            SyncStatus.UpToDate(doc.household, lastSent)
        } else {
            SyncStatus.Waiting(doc.household, waiting, if (waiting == turnedDown) "refused by the server" else reason)
        }
    }
}
