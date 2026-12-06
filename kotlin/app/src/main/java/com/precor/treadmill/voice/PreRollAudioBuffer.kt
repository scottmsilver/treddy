package com.precor.treadmill.voice

/**
 * Bounded FIFO ring buffer of recent raw PCM16 chunks captured on the shared [AudioCapture].
 *
 * Holds up to ~5.1 s (`40 x 128 ms` @ 16 kHz mono = ~160 KB RAM max) so that:
 * - Direct wake handoff can drain the most recent trailing ~384 ms (`drainRecent(3)`) for
 *   same-breath commands ("Hey Treddy, set speed to three"), AND
 * - System 1 -> System 2 escalation can drain the FULL captured utterance (up to ~5 s)
 *   straight into [PendingAudioBuffer] so the user never has to repeat themselves.
 */
internal class PreRollAudioBuffer(
    private val maxChunks: Int = DEFAULT_MAX_CHUNKS,
) {
    companion object {
        // 40 x 128 ms = ~5.1 s of 16 kHz mono PCM16 (~160 KB RAM max)
        const val DEFAULT_MAX_CHUNKS = 40
        // Trailing ~384 ms for direct same-breath wake handoff
        const val DIRECT_WAKE_CHUNKS = 3
    }

    init {
        require(maxChunks > 0) { "maxChunks must be positive" }
    }

    private val queue = ArrayDeque<ByteArray>(minOf(maxChunks, 64))

    @Synchronized
    fun push(bytes: ByteArray, length: Int = bytes.size) {
        val len = minOf(length, bytes.size)
        if (len <= 0) return
        if (queue.size >= maxChunks) {
            queue.removeFirst()
        }
        queue.addLast(bytes.copyOf(len))
    }

    @Synchronized
    fun drainAll(): List<ByteArray> {
        if (queue.isEmpty()) return emptyList()
        val items = queue.toList()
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
        val items = if (queue.size <= count) queue.toList() else queue.toList().takeLast(count)
        queue.clear()
        return items
    }

    /** Non-destructively copies the most recent [count] chunks (e.g. VAD pre-speech onset pad). */
    @Synchronized
    fun snapshotRecent(count: Int): List<ByteArray> {
        if (queue.isEmpty() || count <= 0) return emptyList()
        return if (queue.size <= count) queue.toList() else queue.toList().takeLast(count)
    }

    @Synchronized
    fun clear() {
        queue.clear()
    }

    @Synchronized
    fun size(): Int = queue.size
}
