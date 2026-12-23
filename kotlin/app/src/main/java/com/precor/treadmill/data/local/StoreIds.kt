package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.Program
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.UUID
import kotlin.math.roundToInt

/** What the board reports about a finished run; the same run read twice has the same key. */
data class BoardRunKey(
    val runSeq: Long,
    val elapsedSec: Long,
    val distanceMm: Long,
    val caloriesTenths: Long,
    val endReason: String,
    val programCrc16: Int,
)

object StoreIds {
    // Fixed forever: changing either one gives every run or program a second id.
    private val RUN_NAMESPACE: UUID = UUID.fromString("5f0b8a52-6c1e-4b0e-9a57-0a3d3f6b7c11")
    private val HISTORY_NAMESPACE: UUID = UUID.fromString("c2d94e0f-1b7a-4f35-8e64-7b1f0d2a9e22")

    fun uuid5(ns: UUID, name: String): String {
        val sha = MessageDigest.getInstance("SHA-1")
        sha.update(ByteBuffer.allocate(16).putLong(ns.mostSignificantBits).putLong(ns.leastSignificantBits).array())
        val h = ByteBuffer.wrap(sha.digest(name.toByteArray(Charsets.UTF_8)))
        val msb = (h.long and 0xF000L.inv()) or 0x5000L
        val lsb = (h.long and 0x3FFFFFFFFFFFFFFFL) or Long.MIN_VALUE
        return UUID(msb, lsb).toString()
    }

    fun runId(token: String, key: BoardRunKey): String = uuid5(
        RUN_NAMESPACE,
        with(key) { "$token/$runSeq/$elapsedSec/$distanceMm/$caloriesTenths/$endReason/$programCrc16" },
    )

    fun historyId(profileId: String, p: Program): String =
        uuid5(HISTORY_NAMESPACE, "$profileId/${programFingerprint(p)}/${p.name}")

    /** The program's shape: speed, incline and length of every interval, not their names. */
    fun programFingerprint(p: Program): String =
        p.intervals.joinToString("|") { iv ->
            val spd = (iv.speed * 10.0).roundToInt()
            val inc = (iv.incline * 2.0).roundToInt()
            val dur = iv.duration.roundToInt()
            "$spd,$inc,$dur"
        }

    fun isUuid(s: String): Boolean =
        runCatching { UUID.fromString(s).toString().equals(s, ignoreCase = true) }.getOrDefault(false)
}
