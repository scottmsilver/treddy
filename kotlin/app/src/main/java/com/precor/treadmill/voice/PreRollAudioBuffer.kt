package com.precor.treadmill.voice

/**
 * Bounded FIFO ring buffer of recent raw PCM16 chunks captured on the shared [AudioCapture].
 *
 * Holds up to ~8.2 s (`64 x 128 ms` @ 16 kHz mono = ~256 KB RAM max, exceeding Silero VAD's
 * 6.0 s utterance cap so opening words/negations are never truncated) so that:
 * - Direct wake handoff can drain the most recent trailing ~384 ms (`drainRecent(3)`) for
 *   same-breath commands ("Hey Treddy, set speed to three"), AND
 * - System 1 -> System 2 escalation can drain the FULL captured utterance plus any chunks that
 *   arrived between VAD endpoint and handoff (`drainSince`) straight into [PendingAudioBuffer].
 */
internal class PreRollAudioBuffer(
    private val maxChunks: Int = DEFAULT_MAX_CHUNKS,
) {
    companion object {
        // 64 x 128 ms = ~8.2 s of 16 kHz mono PCM16 (~256 KB RAM max)
        const val DEFAULT_MAX_CHUNKS = 64
        // Trailing ~384 ms for direct same-breath wake handoff
        const val DIRECT_WAKE_CHUNKS = 3
    }

    init {
        require(maxChunks > 0) { "maxChunks must be positive" }
    }

    private data class TimestampedChunk(
        val timestampMs: Long,
        val bytes: ByteArray,
    )

    private val queue = ArrayDeque<TimestampedChunk>(minOf(maxChunks, 64))

    @Synchronized
    fun push(bytes: ByteArray, length: Int = bytes.size, timestampMs: Long = 0L) {
        val len = minOf(length, bytes.size)
        if (len <= 0) return
        if (queue.size >= maxChunks) {
            queue.removeFirst()
        }
        queue.addLast(TimestampedChunk(timestampMs, bytes.copyOf(len)))
    }

    @Synchronized
    fun drainAll(): List<ByteArray> {
        if (queue.isEmpty()) return emptyList()
        val items = queue.map { it.bytes }
        queue.clear()
        return items
    }

    /** Drains chunks strictly newer than [afterTimestampMs] in chronological order and clears the buffer. */
    @Synchronized
    fun drainSince(afterTimestampMs: Long): List<ByteArray> {
        if (queue.isEmpty()) return emptyList()
        val items = queue.filter { it.timestampMs > afterTimestampMs }.map { it.bytes }
        queue.clear()
        return items
    }

    /** Drains at most the most recent [count] chunks in chronological FIFO order and clears the buffer. */
    @Synchronized
    fun drainRecent(count: Int): List<ByteArray> {
        if (queue.isEmpty() || count <= 0) {
            queue.clear()
            return emptyList()
        }
        val items = (if (queue.size <= count) queue.toList() else queue.toList().takeLast(count)).map { it.bytes }
        queue.clear()
        return items
    }

    /** Non-destructively copies the most recent [count] chunks (e.g. VAD pre-speech onset pad). */
    @Synchronized
    fun snapshotRecent(count: Int): List<ByteArray> {
        if (queue.isEmpty() || count <= 0) return emptyList()
        return (if (queue.size <= count) queue.toList() else queue.toList().takeLast(count)).map { it.bytes }
    }

    /**
     * Non-destructively returns the most recent [maxChunks] chunks in chronological order without
     * modifying the buffer (used by Stage 2 wake verification so pre-roll audio stays intact if accepted).
     */
    @Synchronized
    fun peekRecent(maxChunks: Int): List<ByteArray> = snapshotRecent(maxChunks)

    @Synchronized
    fun clear() {
        queue.clear()
    }

    @Synchronized
    fun size(): Int = queue.size
}
