package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.*
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.time.Instant
import java.util.UUID
import kotlin.math.roundToInt

/**
 * Reads the elements of an old board's `esp32tap-backup` file: each is either a hex-encoded
 * binary record, as the Wi-Fi firmware stored them, or a plain JSON object.
 */
internal class BoardBackupDecoder(private val json: Json) {

    private data class DecodedEntry(
        val id: String,
        val prompt: String,
        val source: String,
        val completed: Boolean,
        val lastInterval: Int,
        val lastElapsedSec: Int,
        val timesUsed: Int,
        val createdIso: String,
        val program: Program,
    )

    fun workout(elem: JsonElement): SavedWorkout? {
        return when (elem) {
            is JsonPrimitive -> {
                if (!elem.isString) return null
                val bytes = hexToBytes(elem.content) ?: return null
                val e = decodeBinaryEntry(bytes) ?: return null
                val totalDur = e.program.intervals.sumOf { it.duration }.roundToInt()
                SavedWorkout(
                    id = e.id.ifBlank { UUID.randomUUID().toString() },
                    name = e.program.name,
                    program = e.program,
                    createdAt = e.createdIso,
                    source = e.source,
                    prompt = e.prompt,
                    timesUsed = e.timesUsed,
                    totalDuration = totalDur,
                )
            }
            is JsonObject -> runCatching { json.decodeFromJsonElement(SavedWorkout.serializer(), elem) }.getOrNull()
            else -> null
        }
    }

    fun history(elem: JsonElement): HistoryEntry? {
        return when (elem) {
            is JsonPrimitive -> {
                if (!elem.isString) return null
                val bytes = hexToBytes(elem.content) ?: return null
                val e = decodeBinaryEntry(bytes) ?: return null
                val totalDur = e.program.intervals.sumOf { it.duration }
                HistoryEntry(
                    id = e.id.ifBlank { UUID.randomUUID().toString() },
                    prompt = e.prompt.ifBlank { null },
                    program = e.program,
                    createdAt = e.createdIso,
                    totalDuration = totalDur,
                    completed = e.completed,
                    lastInterval = e.lastInterval,
                    lastElapsed = e.lastElapsedSec.toDouble(),
                )
            }
            is JsonObject -> runCatching { json.decodeFromJsonElement(HistoryEntry.serializer(), elem) }.getOrNull()
            else -> null
        }
    }

    fun run(elem: JsonElement): RunRecord? {
        return when (elem) {
            is JsonPrimitive -> {
                if (!elem.isString) return null
                val bytes = hexToBytes(elem.content) ?: return null
                decodeBinaryRun(bytes)
            }
            is JsonObject -> runCatching { json.decodeFromJsonElement(RunRecord.serializer(), elem) }.getOrNull()
            else -> null
        }
    }

    private fun decodeBinaryEntry(b: ByteArray): DecodedEntry? {
        if (b.isEmpty()) return null
        val buf = ByteBuffer.wrap(b).order(ByteOrder.LITTLE_ENDIAN)
        fun u8(): Int? = if (buf.remaining() >= 1) buf.get().toInt() and 0xFF else null
        fun u32(): Long? = if (buf.remaining() >= 4) buf.int.toLong() and 0xFFFFFFFFL else null
        fun i32(): Int? = if (buf.remaining() >= 4) buf.int else null
        fun str(): String? {
            val len = u8() ?: return null
            if (buf.remaining() < len) return null
            val bytes = ByteArray(len)
            buf.get(bytes)
            return bytes.toString(Charsets.UTF_8)
        }

        val ver = u8() ?: return null
        val createdEpoch: Long = when (ver) {
            1 -> 0L
            2 -> {
                u8() ?: return null // profile
                u32() ?: return null
            }
            else -> return null
        }
        val sourceCode = u8() ?: return null
        val source = when (sourceCode) {
            1 -> "generated"
            2 -> "gpx"
            else -> "manual"
        }
        val completed = (u8() ?: return null) != 0
        val lastIv = (u32() ?: return null).toInt()
        val lastElapsed = (u32() ?: return null).toInt()
        val timesUsed = (u32() ?: return null).toInt()
        val id = str() ?: return null
        val prompt = str() ?: return null
        val manual = (u8() ?: return null) != 0
        val count = u8() ?: return null
        if (count <= 0 || count > 24) return null
        val name = str() ?: return null
        val intervals = mutableListOf<Interval>()
        repeat(count) {
            val ivName = str() ?: return null
            val dur = (u32() ?: return null).toDouble()
            val spdTenths = i32() ?: return null
            val incHalf = i32() ?: return null
            intervals += Interval(
                name = ivName,
                duration = dur,
                speed = spdTenths / 10.0,
                incline = incHalf / 2.0,
            )
        }
        val createdIso = if (createdEpoch > 0L) Instant.ofEpochSecond(createdEpoch).toString() else ""
        return DecodedEntry(
            id = id,
            prompt = prompt,
            source = source,
            completed = completed,
            lastInterval = lastIv,
            lastElapsedSec = lastElapsed,
            timesUsed = timesUsed,
            createdIso = createdIso,
            program = Program(name = name, manual = manual, intervals = intervals),
        )
    }

    private fun decodeBinaryRun(b: ByteArray): RunRecord? {
        if (b.isEmpty()) return null
        val buf = ByteBuffer.wrap(b).order(ByteOrder.LITTLE_ENDIAN)
        fun u8(): Int? = if (buf.remaining() >= 1) buf.get().toInt() and 0xFF else null
        fun u32(): Long? = if (buf.remaining() >= 4) buf.int.toLong() and 0xFFFFFFFFL else null
        fun u64(): Long? = if (buf.remaining() >= 8) buf.long else null
        fun str(): String? {
            val len = u8() ?: return null
            if (buf.remaining() < len) return null
            val bytes = ByteArray(len)
            buf.get(bytes)
            return bytes.toString(Charsets.UTF_8)
        }

        val ver = u8() ?: return null
        val startedEpoch: Long
        val endedEpoch: Long
        when (ver) {
            3 -> {
                startedEpoch = 0L
                endedEpoch = 0L
            }
            4 -> {
                u8() ?: return null // profile
                startedEpoch = u32() ?: return null
                endedEpoch = u32() ?: return null
            }
            else -> return null
        }
        val endReasonCode = u8() ?: return null
        val endReason = when (endReasonCode) {
            1 -> "user_stop"
            2 -> "program_complete"
            3 -> "disconnect"
            else -> "in_progress"
        }
        val programCompleted = (u8() ?: return null) != 0
        val isManual = (u8() ?: return null) != 0
        val elapsedSec = (u32() ?: return null).toDouble()
        val distMilli = (u32() ?: return null) / 1000.0
        val vertTenths = (u32() ?: return null) / 10.0
        val calsTenths = (u32() ?: return null) / 10.0
        u64() ?: return null // fingerprint
        val id = str() ?: return null
        val programName = str() ?: return null
        return RunRecord(
            id = id.ifBlank { UUID.randomUUID().toString() },
            startedAt = if (startedEpoch > 0L) Instant.ofEpochSecond(startedEpoch).toString() else null,
            endedAt = if (endedEpoch > 0L) Instant.ofEpochSecond(endedEpoch).toString() else null,
            elapsed = elapsedSec,
            distance = distMilli,
            vertFeet = vertTenths,
            calories = calsTenths,
            endReason = endReason,
            programName = programName.ifBlank { null },
            programCompleted = programCompleted,
            isManual = isManual,
        )
    }

    private fun hexToBytes(hex: String): ByteArray? {
        val clean = hex.trim()
        if (clean.length % 2 != 0 || clean.isEmpty()) return null
        val out = ByteArray(clean.length / 2)
        for (i in out.indices) {
            val hi = Character.digit(clean[i * 2], 16)
            val lo = Character.digit(clean[i * 2 + 1], 16)
            if (hi < 0 || lo < 0) return null
            out[i] = ((hi shl 4) or lo).toByte()
        }
        return out
    }
}
