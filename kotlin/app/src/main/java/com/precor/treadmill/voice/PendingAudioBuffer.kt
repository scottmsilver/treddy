package com.precor.treadmill.voice

/**
 * Bounded FIFO buffer for PCM16 base64 audio chunks captured while the
 * on-demand Gemini Live WebSocket completes its handshake + setupComplete.
 *
 * Drops the oldest chunk on overflow so memory stays strictly bounded (~5 s at 128 ms/chunk)
 * and the most recent speech is preserved without clipping.
 */
internal class PendingAudioBuffer(
    private val maxChunks: Int = DEFAULT_MAX_CHUNKS,
) {
    companion object {
        // 40 x 128 ms = ~5.1 s of 16 kHz mono PCM16 (~220 KB base64 max)
        const val DEFAULT_MAX_CHUNKS = 40
    }

    init {
        require(maxChunks > 0) { "maxChunks must be positive" }
    }

    private val queue = ArrayDeque<String>(minOf(maxChunks, 64))

    @Synchronized
    fun enqueue(chunk: String) {
        if (queue.size >= maxChunks) {
            queue.removeFirst()
        }
        queue.addLast(chunk)
    }

    @Synchronized
    fun drainAll(): List<String> {
        if (queue.isEmpty()) return emptyList()
        val items = queue.toList()
        queue.clear()
        return items
    }

    @Synchronized
    fun clear() {
        queue.clear()
    }

    @Synchronized
    fun size(): Int = queue.size
}
