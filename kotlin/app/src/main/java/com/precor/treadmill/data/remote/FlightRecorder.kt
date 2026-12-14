package com.precor.treadmill.data.remote

import android.util.Log
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.BufferedReader
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStreamReader
import java.util.zip.GZIPInputStream
import java.util.zip.GZIPOutputStream

/**
 * Persistent, bounded, space-efficient non-blocking JSONL diagnostic flight recorder on the tablet.
 *
 * Schema v2:
 * - Writes one anchor header per file (and on first write after app restart):
 *     `{"v":2,"t0":"<iso>","m0":<mono_ms>}`
 * - Writes compact delta-ms event records with 1-2 char keys:
 *     `{"d":<delta_ms>,"c":"u|h|w|s|g|p|b",...}`
 * - Keeps active `flight_recorder.jsonl` uncompressed (default 256 KB) for instant `adb` tailing,
 *   and rotates into up to [maxArchives] gzipped segments (`flight_recorder.1.jsonl.gz` .. `.16.jsonl.gz`),
 *   storing ~70,000+ events (months of daily workouts) in <700 KB on disk.
 *
 * Pullable from adb via:
 *   `adb exec-out run-as com.precor.treadmill cat files/flight_recorder.jsonl`
 */
class FlightRecorder(
    private val logDir: File?,
    private val maxFileBytes: Long = DEFAULT_MAX_FILE_BYTES,
    private val maxArchives: Int = DEFAULT_MAX_ARCHIVES,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
    private val wallTimeIso: () -> String = { java.time.Instant.now().toString() },
    private val logSink: (String) -> Unit = { line -> runCatching { Log.i(TAG, line) } },
    scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
) {
    companion object {
        private const val TAG = "FlightRecorder"
        const val SCHEMA_VERSION = 2
        const val ACTIVE_FILENAME = "flight_recorder.jsonl"
        const val LEGACY_PREV_FILENAME = "flight_recorder.prev.jsonl"
        const val DEFAULT_MAX_FILE_BYTES = 262_144L // 256 KB uncompressed active file
        const val DEFAULT_MAX_ARCHIVES = 16 // ~16x ~20-25 KB gzipped (~350-400 KB) + 256 KB active
        private const val CHANNEL_CAPACITY = 256
        private const val MAX_TAIL_LINES = 16
        private const val MAX_TAIL_LINE_CHARS = 160
        private const val MAX_FLIGHT_ITEMS = 64
        private val SECRET_REGEX = Regex(
            """(?i)(Bearer\s+[A-Za-z0-9._~+/=-]+|AIza[0-9A-Za-z_-]{10,}|auth_tokens/[^\s"'&]+)""",
        )

        fun archiveFile(dir: File, index: Int): File =
            File(dir, "flight_recorder.$index.jsonl.gz")

        /**
         * Reads all persisted flight-recorder lines in chronological order across
         * gzipped archives (`maxArchives..1`) followed by the active `flight_recorder.jsonl`.
         */
        fun readAllLines(dir: File, maxArchives: Int = DEFAULT_MAX_ARCHIVES): List<String> {
            val out = mutableListOf<String>()
            for (idx in maxArchives downTo 1) {
                val gz = archiveFile(dir, idx)
                if (!gz.exists() || gz.length() == 0L) continue
                runCatching {
                    BufferedReader(
                        InputStreamReader(
                            GZIPInputStream(BufferedInputStream(FileInputStream(gz))),
                            Charsets.UTF_8,
                        ),
                    ).use { reader ->
                        reader.forEachLine { line ->
                            if (line.isNotBlank()) out.add(line)
                        }
                    }
                }
            }
            val active = File(dir, ACTIVE_FILENAME)
            if (active.exists() && active.length() > 0L) {
                runCatching {
                    active.forEachLine(Charsets.UTF_8) { line ->
                        if (line.isNotBlank()) out.add(line)
                    }
                }
            }
            return out
        }

        internal fun redactSecrets(input: String): String =
            SECRET_REGEX.replace(input, "[REDACTED]")
    }

    private sealed interface Entry {
        data class Record(
            val monoMs: Long,
            val wallIso: String,
            val buildLine: (deltaMs: Long) -> String,
        ) : Entry

        data class Flush(val done: CompletableDeferred<Unit>) : Entry
    }

    private val channel = Channel<Entry>(
        capacity = CHANNEL_CAPACITY,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )

    // Owned exclusively by the single writer coroutine below.
    private var anchorMonoMs: Long? = null

    init {
        scope.launch {
            for (entry in channel) {
                when (entry) {
                    is Entry.Record -> processRecord(entry)
                    is Entry.Flush -> entry.done.complete(Unit)
                }
            }
        }
    }

    fun recordUi(action: String, details: Map<String, Any?> = emptyMap()) {
        emit("u", action, details)
    }

    fun recordHttp(
        lane: String,
        method: String,
        path: String,
        query: String?,
        code: Int?,
        totalMs: Long,
        connReused: Boolean,
        connectMs: Long,
        tlsMs: Long,
        errorSnippet: String? = null,
    ) {
        val compactPath = path.removePrefix("/api/")
        val event = if (!query.isNullOrBlank()) "$method $compactPath?$query" else "$method $compactPath"
        val details = LinkedHashMap<String, Any?>()
        details["l"] = when (lane) {
            "STOP" -> "S"
            "REST" -> "R"
            else -> lane
        }
        if (code != null) details["st"] = code
        details["ms"] = totalMs
        details["r"] = if (connReused) 1 else 0
        if (!connReused && connectMs > 0L) details["cm"] = connectMs
        if (!connReused && tlsMs > 0L) details["tm"] = tlsMs
        if (!errorSnippet.isNullOrBlank()) details["err"] = errorSnippet.take(240)
        emit("h", event, details)
    }

    fun recordWsLifecycle(event: String, details: Map<String, Any?> = emptyMap()) {
        emit("w", event.removePrefix("ws_"), details)
    }

    fun recordWsStatusEdge(changes: Map<String, Any?>) {
        if (changes.isEmpty()) return
        emit("s", null, changes)
    }

    fun recordWsProgramEdge(changes: Map<String, Any?>) {
        if (changes.isEmpty()) return
        emit("g", null, changes)
    }

    fun recordPauseCtrl(event: String, details: Map<String, Any?> = emptyMap()) {
        emit("p", event, details)
    }

    fun recordBle(event: String, details: Map<String, Any?> = emptyMap()) {
        emit("bt", event, details)
    }

    fun recordBoardSnapshot(
        trigger: String,
        safety: Map<String, JsonElement>,
        criticalEvents: List<String>,
        recentEvents: List<String>,
        tailLines: List<String>,
        flight: List<String> = emptyList(),
    ) {
        val mono = clockMs()
        val wall = wallTimeIso()
        val boundedTail = tailLines.takeLast(MAX_TAIL_LINES).map { it.take(MAX_TAIL_LINE_CHARS) }
        val boundedFlight = flight.takeLast(MAX_FLIGHT_ITEMS).map { it.take(64) }
        val boundedCrit = criticalEvents.take(16).map { it.take(128) }
        val boundedRecent = recentEvents.take(16).map { it.take(128) }
        channel.trySend(
            Entry.Record(mono, wall) { deltaMs ->
                buildJsonObject {
                    put("d", deltaMs)
                    put("c", "b")
                    put("e", trigger)
                    put("sf", JsonObject(safety))
                    if (boundedFlight.isNotEmpty()) {
                        put("fl", buildJsonArray { boundedFlight.forEach { add(JsonPrimitive(it)) } })
                    }
                    if (boundedCrit.isNotEmpty()) {
                        put("ce", buildJsonArray { boundedCrit.forEach { add(JsonPrimitive(it)) } })
                    }
                    if (boundedRecent.isNotEmpty()) {
                        put("re", buildJsonArray { boundedRecent.forEach { add(JsonPrimitive(it)) } })
                    }
                    if (boundedTail.isNotEmpty()) {
                        put("tl", buildJsonArray { boundedTail.forEach { add(JsonPrimitive(it)) } })
                    }
                }.toString()
            },
        )
    }

    /** Deterministically waits for all previously enqueued lines to reach disk. */
    suspend fun flushForTest() {
        val barrier = CompletableDeferred<Unit>()
        channel.send(Entry.Flush(barrier))
        barrier.await()
    }

    private fun emit(category: String, event: String?, details: Map<String, Any?>) {
        val mono = clockMs()
        val wall = wallTimeIso()
        val snapshot = if (details.isEmpty()) emptyMap() else LinkedHashMap(details)
        channel.trySend(
            Entry.Record(mono, wall) { deltaMs ->
                buildJsonObject {
                    put("d", deltaMs)
                    put("c", category)
                    if (event != null) put("e", event)
                    for ((k, v) in snapshot) {
                        put(k, toJsonElement(v))
                    }
                }.toString()
            },
        )
    }

    private fun toJsonElement(value: Any?): JsonElement = when (value) {
        null -> JsonNull
        is JsonElement -> value
        is Boolean -> JsonPrimitive(value)
        is Number -> JsonPrimitive(value)
        is String -> JsonPrimitive(value)
        is Iterable<*> -> JsonArray(value.map { toJsonElement(it) })
        is Map<*, *> -> JsonObject(value.entries.associate { (k, v) -> k.toString() to toJsonElement(v) })
        else -> JsonPrimitive(value.toString())
    }

    private fun buildHeader(wallIso: String, monoMs: Long): String =
        buildJsonObject {
            put("v", SCHEMA_VERSION)
            put("t0", wallIso)
            put("m0", monoMs)
        }.toString()

    private fun processRecord(entry: Entry.Record) {
        val dir = logDir
        if (dir == null) {
            val anchor = anchorMonoMs ?: entry.monoMs.also { anchorMonoMs = it }
            val line = redactSecrets(entry.buildLine(entry.monoMs - anchor))
            runCatching { logSink(line) }
            return
        }

        runCatching {
            if (!dir.exists()) dir.mkdirs()
            val active = File(dir, ACTIVE_FILENAME)

            // If we need an anchor (first write of this process or brand-new/empty file),
            // establish anchorMonoMs before rendering deltaMs.
            var needsHeader = anchorMonoMs == null || !active.exists() || active.length() == 0L
            if (needsHeader) {
                anchorMonoMs = entry.monoMs
            }

            var deltaMs = entry.monoMs - (anchorMonoMs ?: entry.monoMs)
            var line = redactSecrets(entry.buildLine(deltaMs))
            var lineBytes = line.toByteArray(Charsets.UTF_8)
            var headerBytes: ByteArray? = if (needsHeader) {
                buildHeader(entry.wallIso, entry.monoMs).toByteArray(Charsets.UTF_8)
            } else {
                null
            }
            val addedBytes = (headerBytes?.let { it.size + 1L } ?: 0L) + lineBytes.size + 1L

            if (active.exists() && active.length() > 0L && active.length() + addedBytes > maxFileBytes) {
                rotateActiveFile(dir, active)
                // New file starts cleanly anchored at this record.
                anchorMonoMs = entry.monoMs
                deltaMs = 0L
                line = redactSecrets(entry.buildLine(deltaMs))
                lineBytes = line.toByteArray(Charsets.UTF_8)
                headerBytes = buildHeader(entry.wallIso, entry.monoMs).toByteArray(Charsets.UTF_8)
                needsHeader = true
            }

            runCatching { logSink(line) }

            FileOutputStream(active, true).use { out ->
                if (needsHeader && headerBytes != null) {
                    out.write(headerBytes)
                    out.write('\n'.code)
                }
                out.write(lineBytes)
                out.write('\n'.code)
            }
        }
    }

    private fun rotateActiveFile(dir: File, active: File) {
        // Clean up legacy v1 uncompressed prev file if left over from an upgrade.
        val legacyPrev = File(dir, LEGACY_PREV_FILENAME)
        if (legacyPrev.exists()) legacyPrev.delete()

        if (maxArchives <= 0) {
            active.delete()
            return
        }

        // Shift existing gzipped archives: .(maxArchives-1) -> .maxArchives, ..., .1 -> .2
        val oldest = archiveFile(dir, maxArchives)
        if (oldest.exists()) oldest.delete()
        for (idx in (maxArchives - 1) downTo 1) {
            val src = archiveFile(dir, idx)
            if (src.exists()) {
                val dst = archiveFile(dir, idx + 1)
                if (dst.exists()) dst.delete()
                if (!src.renameTo(dst)) {
                    src.copyTo(dst, overwrite = true)
                    src.delete()
                }
            }
        }

        // Stream-compress active file into .1.jsonl.gz via temp file, then replace.
        val target = archiveFile(dir, 1)
        val tmp = File(dir, "flight_recorder.1.jsonl.gz.tmp")
        val compressedOk = runCatching {
            BufferedInputStream(FileInputStream(active)).use { input ->
                GZIPOutputStream(BufferedOutputStream(FileOutputStream(tmp))).use { gzOut ->
                    val buf = ByteArray(8192)
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        gzOut.write(buf, 0, n)
                    }
                }
            }
            if (target.exists()) target.delete()
            if (!tmp.renameTo(target)) {
                tmp.copyTo(target, overwrite = true)
                tmp.delete()
            }
            true
        }.getOrDefault(false)

        if (!compressedOk && tmp.exists()) {
            tmp.delete()
        }
        active.delete()
    }
}
