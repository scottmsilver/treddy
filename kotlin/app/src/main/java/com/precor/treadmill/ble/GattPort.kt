package com.precor.treadmill.ble

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.withTimeoutOrNull

enum class GattPriority(val rank: Int) {
    P0_STOP_PAUSE(0),
    P1_MOTION_CONTROL(1),
    P2_BULK_OTA(2),
}

enum class GattWriteType {
    WITH_RESPONSE,
    NO_RESPONSE,
}

data class GattNotification(
    val charId: Int,
    val payload: ByteArray,
) {
    override fun equals(other: Any?): Boolean {
        if (this === other) return true
        if (other !is GattNotification) return false
        return charId == other.charId && payload.contentEquals(other.payload)
    }

    override fun hashCode(): Int = 31 * charId + payload.contentHashCode()
}

/**
 * Exception carrying a BLE GATT / ATT status code (e.g., `0x81..0x8B` application rejects,
 * `133` GATT_ERROR, `201` ERROR_GATT_WRITE_REQUEST_BUSY).
 */
class GattException(
    val status: Int,
    message: String = "GATT error status=0x${status.toString(16)}",
    cause: Throwable? = null,
) : Exception(message, cause) {
    companion object {
        const val STATUS_SUCCESS = 0
        const val STATUS_GATT_ERROR_133 = 133
        const val STATUS_WRITE_BUSY_201 = 201
        const val STATUS_TIMEOUT = -1
        const val STATUS_DISCONNECTED = -2
        const val STATUS_PREEMPTED = -3
    }

    val attError: TreddyBleProtocol.AttError?
        get() = TreddyBleProtocol.AttError.fromCode(status)
}

/**
 * Abstract BLE GATT transport port implemented by:
 * - [AndroidBleGattPort] (Direct BLE over Android `BluetoothGatt`)
 * - [BridgeGattPort] (Pi Wi-Fi-to-BLE binary WebSocket bridge `TRDY-BRIDGE v1`)
 * - [SmartGattPort] (auto-selecting Direct BLE with Bridge fallback)
 * - Test doubles (`ChaosGattPort`) in JVM unit tests
 */
interface GattPort {
    val connected: StateFlow<Boolean>
    val notifications: SharedFlow<GattNotification>
    val transportLabel: String
    val activeTransportFlow: StateFlow<String>? get() = null

    fun connect()
    fun disconnect()

    /** Debug builds' torture test only: lose the link the way a real fault does, without a clean close. */
    fun dropLinkForTest() {}

    suspend fun write(
        charId: Int,
        payload: ByteArray,
        writeType: GattWriteType = GattWriteType.WITH_RESPONSE,
        priority: GattPriority = GattPriority.P1_MOTION_CONTROL,
        coalesceKey: String? = null,
    )

    suspend fun read(
        charId: Int,
        priority: GattPriority = GattPriority.P2_BULK_OTA,
    ): ByteArray
}

/**
 * Low-level single-operation GATT driver wrapped by [SerializedGattActor].
 */
interface RawGattOperations {
    suspend fun executeWrite(charId: Int, payload: ByteArray, writeType: GattWriteType)
    suspend fun executeRead(charId: Int): ByteArray
}

/**
 * Single-actor serialized GATT operation scheduler implementing:
 * - Strict 1-in-flight GATT operation serialization (no overlapping Android GATT callbacks)
 * - P0 `CMD_STOP_PAUSE` preemption: cancels all queued P1/P2 ops, and if an in-flight P2 op
 *   has not finished within [p0PreemptTimeoutMs] (default `300 ms`), cancels/preempts it!
 * - P1 coalescing by [coalesceKey] (e.g., `"speed"`, `"incline"`) so only the latest slider value sends
 * - Bounded [opTimeoutMs] (default `1500 ms`) per operation
 * - Automatic short retry on `ERROR_GATT_WRITE_REQUEST_BUSY (201)`
 */
class SerializedGattActor(
    private val ops: RawGattOperations,
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
    private val opTimeoutMs: Long = DEFAULT_OP_TIMEOUT_MS,
    private val p0PreemptTimeoutMs: Long = DEFAULT_P0_PREEMPT_MS,
    private val busyRetryDelayMs: Long = 20L,
    private val maxBusyRetries: Int = 3,
    private val onPreempt: (String) -> Unit = {},
) {
    companion object {
        const val DEFAULT_OP_TIMEOUT_MS = 1_500L
        const val DEFAULT_P0_PREEMPT_MS = 300L
    }

    private sealed class QueuedOp(
        val priority: GattPriority,
        val coalesceKey: String?,
        val deferred: CompletableDeferred<ByteArray>,
    ) {
        class Write(
            val charId: Int,
            val payload: ByteArray,
            val writeType: GattWriteType,
            priority: GattPriority,
            coalesceKey: String?,
            deferred: CompletableDeferred<ByteArray>,
        ) : QueuedOp(priority, coalesceKey, deferred)

        class Read(
            val charId: Int,
            priority: GattPriority,
            deferred: CompletableDeferred<ByteArray>,
        ) : QueuedOp(priority, null, deferred)
    }

    private val lock = Any()
    private val queue = ArrayDeque<QueuedOp>()
    private var inFlightOp: QueuedOp? = null
    private var inFlightJob: Job? = null
    private var pumpJob: Job? = null
    private var p0PreemptJob: Job? = null

    suspend fun enqueueWrite(
        charId: Int,
        payload: ByteArray,
        writeType: GattWriteType,
        priority: GattPriority,
        coalesceKey: String? = null,
    ) {
        val deferred = CompletableDeferred<ByteArray>()
        val op = QueuedOp.Write(charId, payload, writeType, priority, coalesceKey, deferred)
        submit(op)
        deferred.await()
    }

    suspend fun enqueueRead(
        charId: Int,
        priority: GattPriority = GattPriority.P2_BULK_OTA,
    ): ByteArray {
        val deferred = CompletableDeferred<ByteArray>()
        val op = QueuedOp.Read(charId, priority, deferred)
        submit(op)
        return deferred.await()
    }

    fun cancelAll(reason: String = "disconnected") {
        val toCancel = mutableListOf<QueuedOp>()
        var activeJob: Job? = null
        var preempt: Job? = null
        synchronized(lock) {
            while (queue.isNotEmpty()) {
                toCancel += queue.removeFirst()
            }
            inFlightOp?.let { toCancel += it }
            activeJob = inFlightJob
            preempt = p0PreemptJob
            inFlightOp = null
            inFlightJob = null
            p0PreemptJob = null
        }
        preempt?.cancel()
        activeJob?.cancel(CancellationException(reason))
        val err = GattException(GattException.STATUS_DISCONNECTED, reason)
        toCancel.forEach { it.deferred.completeExceptionally(err) }
    }

    private fun submit(op: QueuedOp) {
        val dropped = mutableListOf<QueuedOp>()
        var needPreemptInFlightP2 = false
        synchronized(lock) {
            if (op.priority == GattPriority.P0_STOP_PAUSE) {
                // P0 cancels all queued P1/P2 ops immediately
                val iter = queue.iterator()
                while (iter.hasNext()) {
                    val existing = iter.next()
                    if (existing.priority != GattPriority.P0_STOP_PAUSE) {
                        iter.remove()
                        dropped += existing
                    }
                }
                if (inFlightOp?.priority == GattPriority.P2_BULK_OTA && p0PreemptJob == null) {
                    needPreemptInFlightP2 = true
                }
            } else if (op.coalesceKey != null) {
                // Replace any queued op with the same coalesceKey
                val iter = queue.iterator()
                while (iter.hasNext()) {
                    val existing = iter.next()
                    if (existing.coalesceKey == op.coalesceKey) {
                        iter.remove()
                        dropped += existing
                    }
                }
            }

            // Insert in priority order (FIFO within same priority)
            val insertIdx = queue.indexOfFirst { it.priority.rank > op.priority.rank }
            if (insertIdx < 0) {
                queue.addLast(op)
            } else {
                queue.add(insertIdx, op)
            }

            if (needPreemptInFlightP2) {
                val targetOp = inFlightOp
                val targetJob = inFlightJob
                p0PreemptJob = scope.launch {
                    delay(p0PreemptTimeoutMs)
                    val shouldCancel = synchronized(lock) {
                        inFlightOp === targetOp && targetOp != null
                    }
                    if (shouldCancel) {
                        onPreempt("p0_preempt_p2_${p0PreemptTimeoutMs}ms")
                        targetJob?.cancel(CancellationException("preempted_by_p0"))
                        targetOp?.deferred?.completeExceptionally(
                            GattException(GattException.STATUS_PREEMPTED, "Preempted by P0 Stop/Pause"),
                        )
                    }
                }
            }

            if (pumpJob?.isActive != true) {
                pumpJob = scope.launch { pumpLoop() }
            }
        }

        if (dropped.isNotEmpty()) {
            val err = GattException(GattException.STATUS_PREEMPTED, "Superseded or preempted")
            dropped.forEach { it.deferred.completeExceptionally(err) }
        }
    }

    private suspend fun pumpLoop() {
        while (true) {
            val next = synchronized(lock) {
                if (queue.isEmpty()) {
                    pumpJob = null
                    return
                }
                val op = queue.removeFirst()
                inFlightOp = op
                op
            }

            val job = scope.launch {
                try {
                    val result = executeWithRetry(next)
                    next.deferred.complete(result)
                } catch (e: CancellationException) {
                    if (!next.deferred.isCompleted) {
                        next.deferred.completeExceptionally(
                            GattException(GattException.STATUS_PREEMPTED, e.message ?: "Cancelled", e),
                        )
                    }
                } catch (t: Throwable) {
                    if (!next.deferred.isCompleted) {
                        next.deferred.completeExceptionally(t)
                    }
                }
            }
            synchronized(lock) {
                inFlightJob = job
            }
            job.join()
            val preemptToCancel = synchronized(lock) {
                if (inFlightOp === next) {
                    inFlightOp = null
                    inFlightJob = null
                }
                p0PreemptJob.also { p0PreemptJob = null }
            }
            preemptToCancel?.cancel()
        }
    }

    private suspend fun executeWithRetry(op: QueuedOp): ByteArray {
        var attempt = 0
        while (true) {
            try {
                return withTimeout(opTimeoutMs) {
                    when (op) {
                        is QueuedOp.Write -> {
                            ops.executeWrite(op.charId, op.payload, op.writeType)
                            ByteArray(0)
                        }
                        is QueuedOp.Read -> ops.executeRead(op.charId)
                    }
                }
            } catch (e: GattException) {
                if (e.status == GattException.STATUS_WRITE_BUSY_201 && attempt < maxBusyRetries) {
                    attempt++
                    delay(busyRetryDelayMs * attempt)
                    continue
                }
                throw e
            } catch (e: kotlinx.coroutines.TimeoutCancellationException) {
                throw GattException(GattException.STATUS_TIMEOUT, "GATT op timed out after ${opTimeoutMs}ms", e)
            }
        }
    }
}
