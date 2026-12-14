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
import java.io.File
import java.io.FileOutputStream

/**
 * Persistent, bounded, non-blocking JSONL diagnostic flight recorder on the tablet.
 *
 * Captures UI button taps, HTTP request/TLS/connection-reuse timing and error bodies,
 * WebSocket lifecycle/silence gaps, status/program state edges, pause/resume controller
 * decisions, and board `/api/log` safety snapshots into `flight_recorder.jsonl`
 * (rotated to `flight_recorder.prev.jsonl` at [maxFileBytes], 2 MB total across days).
 *
 * Pullable from adb via:
 *   `adb exec-out run-as com.precor.treadmill cat files/flight_recorder.jsonl`
 */
class FlightRecorder(
    private val logDir: File?,
    private val maxFileBytes: Long = 1_048_576L,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
    private val wallTimeIso: () -> String = { java.time.Instant.now().toString() },
    private val logSink: (String) -> Unit = { line -> runCatching { Log.i(TAG, line) } },
    scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
) {
    companion object {
        private const val TAG = "FlightRecorder"
        const val ACTIVE_FILENAME = "flight_recorder.jsonl"
        const val PREV_FILENAME = "flight_recorder.prev.jsonl"
        private const val CHANNEL_CAPACITY = 256
        private const val MAX_TAIL_LINES = 20
        private const val MAX_TAIL_LINE_CHARS = 200
        private val SECRET_REGEX = Regex(
            """(?i)(Bearer\s+[A-Za-z0-9._~+/=-]+|AIza[0-9A-Za-z_-]{10,}|auth_tokens/[^\s"'&]+)""",
        )

        internal fun redactSecrets(input: String): String =
            SECRET_REGEX.replace(input, "[REDACTED]")
    }

    private sealed interface Entry {
        data class Line(val json: String) : Entry
        data class Flush(val done: CompletableDeferred<Unit>) : Entry
    }

    private val channel = Channel<Entry>(
        capacity = CHANNEL_CAPACITY,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )

    init {
        scope.launch {
            for (entry in channel) {
                when (entry) {
                    is Entry.Line -> writeLineToDisk(entry.json)
                    is Entry.Flush -> entry.done.complete(Unit)
                }
            }
        }
    }

    fun recordUi(action: String, details: Map<String, Any?> = emptyMap()) {
        emit("ui", action, details)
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
        val details = LinkedHashMap<String, Any?>()
        details["lane"] = lane
        details["method"] = method
        details["path"] = path
        if (!query.isNullOrBlank()) details["query"] = query
        if (code != null) details["code"] = code
        details["total_ms"] = totalMs
        details["conn_reused"] = connReused
        if (connectMs >= 0L) details["connect_ms"] = connectMs
        if (tlsMs >= 0L) details["tls_ms"] = tlsMs
        if (!errorSnippet.isNullOrBlank()) details["body"] = errorSnippet.take(384)
        emit("http", "$method $path", details)
    }

    fun recordWsLifecycle(event: String, details: Map<String, Any?> = emptyMap()) {
        emit("ws", event, details)
    }

    fun recordWsStatusEdge(changes: Map<String, Any?>) {
        if (changes.isEmpty()) return
        emit("ws_status", "edge", changes)
    }

    fun recordWsProgramEdge(changes: Map<String, Any?>) {
        if (changes.isEmpty()) return
        emit("ws_program", "edge", changes)
    }

    fun recordPauseCtrl(event: String, details: Map<String, Any?> = emptyMap()) {
        emit("pause_ctrl", event, details)
    }

    fun recordBoardSnapshot(
        trigger: String,
        safety: Map<String, JsonElement>,
        criticalEvents: List<String>,
        recentEvents: List<String>,
        tailLines: List<String>,
    ) {
        val boundedTail = tailLines.takeLast(MAX_TAIL_LINES).map { it.take(MAX_TAIL_LINE_CHARS) }
        val obj = buildJsonObject {
            put("ts", wallTimeIso())
            put("mono_ms", clockMs())
            put("cat", "board_snapshot")
            put("event", trigger)
            put("safety", JsonObject(safety))
            put("critical_events", buildJsonArray { criticalEvents.take(16).forEach { add(JsonPrimitive(it.take(128))) } })
            put("recent_events", buildJsonArray { recentEvents.take(16).forEach { add(JsonPrimitive(it.take(128))) } })
            put("tail_lines", buildJsonArray { boundedTail.forEach { add(JsonPrimitive(it)) } })
        }
        enqueue(obj.toString())
    }

    /** Deterministically waits for all previously enqueued lines to reach disk. */
    suspend fun flushForTest() {
        val barrier = CompletableDeferred<Unit>()
        channel.send(Entry.Flush(barrier))
        barrier.await()
    }

    private fun emit(category: String, event: String, details: Map<String, Any?>) {
        val obj = buildJsonObject {
            put("ts", wallTimeIso())
            put("mono_ms", clockMs())
            put("cat", category)
            put("event", event)
            for ((k, v) in details) {
                put(k, toJsonElement(v))
            }
        }
        enqueue(obj.toString())
    }

    private fun enqueue(rawLine: String) {
        val line = redactSecrets(rawLine)
        runCatching { logSink(line) }
        channel.trySend(Entry.Line(line))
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

    private fun writeLineToDisk(line: String) {
        val dir = logDir ?: return
        runCatching {
            if (!dir.exists()) dir.mkdirs()
            val active = File(dir, ACTIVE_FILENAME)
            val lineBytes = line.toByteArray(Charsets.UTF_8)
            if (active.exists() && active.length() + lineBytes.size + 1L >= maxFileBytes) {
                val prev = File(dir, PREV_FILENAME)
                if (prev.exists()) prev.delete()
                if (!active.renameTo(prev)) {
                    active.copyTo(prev, overwrite = true)
                    active.delete()
                }
            }
            FileOutputStream(active, true).use { out ->
                out.write(lineBytes)
                out.write('\n'.code)
            }
        }
    }
}
