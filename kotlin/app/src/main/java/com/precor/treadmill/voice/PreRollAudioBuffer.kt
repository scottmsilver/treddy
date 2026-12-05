package com.precor.treadmill.voice

/**
 * Bounded FIFO ring buffer of recent raw PCM16 chunks captured during wake-word
 * listening so same-breath commands ("Hey Treddy, set speed to three") are
 * forwarded seamlessly to Gemini Live with zero mic gap or speech clipping.
 */
internal class PreRollAudioBuffer(
    private val maxChunks: Int = DEFAULT_MAX_CHUNKS,
) {
    companion object {
        // 3 x 128 ms = ~384 ms of trailing 16 kHz mono PCM16 (~12 KB RAM max)
        const val DEFAULT_MAX_CHUNKS = 3
    }

    init {
        require(maxChunks > 0) { "maxChunks must be positive" }
    }

    private val queue = ArrayDeque<ByteArray>(maxChunks)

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

    @Synchronized
    fun clear() {
        queue.clear()
    }

    @Synchronized
    fun size(): Int = queue.size
}
