package com.precor.treadmill.voice

/**
 * Pure-Kotlin, zero-allocation streaming openWakeWord feature extraction pipeline.
 *
 * Mirrors official Python openWakeWord `_streaming_features` exactly:
 *  1. Accepts arbitrary-length 16 kHz mono PCM16 LE chunks (e.g. AudioCapture's 2048-sample reads)
 *     and slices exact 1280-sample (80 ms) hops with 480 samples (30 ms) of left context -> [1, 1760].
 *  2. Scales PCM16 shorts by [pcmScale] (default [PCM_SCALE_INT16] = 1.0f -> [-32768, 32767],
 *     matching Python openWakeWord's melspectrogram.onnx dynamic range).
 *  3. Runs [melRunner] on [1, 1760], applies `x / 10f + 2f`, and appends the resulting frames
 *     into a fixed 76-frame circular mel ring buffer.
 *  4. Runs [embeddingRunner] on the latest [76, 32] mel window -> 96-dim embedding, appended into
 *     a fixed 16-frame circular embedding ring buffer.
 *  5. Runs [classifierRunner] on the latest [16, 96] embedding window -> wake-word probability.
 *
 * [reset] restores all ring buffers to a precomputed neutral baseline in microseconds with
 * zero ONNX calls and zero stale audio carryover.
 */
internal class WakeWordFeaturePipeline(
    private val melRunner: MelSpectrogramRunner,
    private val embeddingRunner: EmbeddingRunner,
    private val classifierRunner: ClassifierRunner,
    private val pcmScale: Float = PCM_SCALE_INT16,
) {
    fun interface MelSpectrogramRunner {
        fun compute(samples1760: FloatArray): Array<FloatArray>
    }

    fun interface EmbeddingRunner {
        fun compute(mel76x32: Array<FloatArray>): FloatArray
    }

    fun interface ClassifierRunner {
        fun predict(embeddings16x96: Array<FloatArray>): Float
    }

    companion object {
        const val SAMPLE_RATE = 16_000
        const val HOP_SAMPLES = 1_280          // 80 ms @ 16 kHz
        const val CONTEXT_SAMPLES = 480        // 30 ms left context (3 * 160)
        const val MEL_INPUT_SAMPLES = HOP_SAMPLES + CONTEXT_SAMPLES // 1,760 samples
        const val MEL_BINS = 32
        const val MEL_WINDOW_FRAMES = 76
        const val EMBEDDING_DIM = 96
        const val EMBEDDING_WINDOW_FRAMES = 16

        /** Standard Python openWakeWord scale: raw int16 cast to float32 in [-32768, 32767]. */
        const val PCM_SCALE_INT16 = 1.0f

        /** Normalized [-1, 1] scale (legacy wrapper compatibility if ever needed). */
        const val PCM_SCALE_NORMALIZED = 1.0f / 32768.0f
    }

    // Left context (last 480 samples of previous hop) + remainder staging buffer (< 1280 samples)
    private val rawContext = FloatArray(CONTEXT_SAMPLES)
    private val remainder = FloatArray(HOP_SAMPLES)
    private var remainderLen = 0
    private val melInput = FloatArray(MEL_INPUT_SAMPLES)

    // Precomputed neutral baseline (matches openWakeWord's np.ones((76, 32)) initialization)
    private val baselineMelFrame = FloatArray(MEL_BINS) { 1.0f }
    private val baselineEmbedding: FloatArray

    // Fixed circular buffers — zero per-frame allocations on push or reset
    private val melRing = Array(MEL_WINDOW_FRAMES) { FloatArray(MEL_BINS) { 1.0f } }
    private var melWriteIdx = 0
    private val melWindowView = Array(MEL_WINDOW_FRAMES) { FloatArray(MEL_BINS) }

    private val embeddingRing = Array(EMBEDDING_WINDOW_FRAMES) { FloatArray(EMBEDDING_DIM) }
    private var embWriteIdx = 0
    private val embeddingWindowView = Array(EMBEDDING_WINDOW_FRAMES) { FloatArray(EMBEDDING_DIM) }

    init {
        val initMelWindow = Array(MEL_WINDOW_FRAMES) { baselineMelFrame }
        baselineEmbedding = embeddingRunner.compute(initMelWindow).copyOf(EMBEDDING_DIM)
        reset()
    }

    /**
     * Resets all raw audio, mel, and embedding ring buffers to the precomputed neutral
     * baseline in microseconds with zero ONNX calls and zero stale audio carryover.
     */
    fun reset() {
        rawContext.fill(0f)
        remainderLen = 0
        melWriteIdx = 0
        for (i in 0 until MEL_WINDOW_FRAMES) {
            baselineMelFrame.copyInto(melRing[i])
        }
        embWriteIdx = 0
        for (i in 0 until EMBEDDING_WINDOW_FRAMES) {
            baselineEmbedding.copyInto(embeddingRing[i])
        }
    }

    /**
     * Feeds little-endian 16-bit signed PCM mono audio at 16 kHz and returns one classifier
     * score per complete 1280-sample (80 ms) hop produced.
     */
    fun processPcm16(pcmBytes: ByteArray, length: Int = pcmBytes.size): FloatArray {
        val sampleCount = minOf(length, pcmBytes.size) / 2
        if (sampleCount <= 0) return FloatArray(0)

        val totalHops = (remainderLen + sampleCount) / HOP_SAMPLES
        val scores = if (totalHops > 0) FloatArray(totalHops) else FloatArray(0)
        var scoreIdx = 0
        var bytePos = 0
        var remainingSamples = sampleCount

        while (remainingSamples > 0) {
            val need = HOP_SAMPLES - remainderLen
            val take = minOf(need, remainingSamples)
            for (i in 0 until take) {
                val lo = pcmBytes[bytePos].toInt() and 0xFF
                val hi = pcmBytes[bytePos + 1].toInt()
                val sample = ((hi shl 8) or lo).toShort()
                remainder[remainderLen + i] = sample.toFloat() * pcmScale
                bytePos += 2
            }
            remainderLen += take
            remainingSamples -= take

            if (remainderLen == HOP_SAMPLES) {
                scores[scoreIdx++] = runSingleHop()
                remainderLen = 0
            }
        }

        return scores
    }

    private fun runSingleHop(): Float {
        // 1. Assemble [480 left-context] + [1280 current hop] = 1760 samples
        rawContext.copyInto(melInput, destinationOffset = 0, startIndex = 0, endIndex = CONTEXT_SAMPLES)
        remainder.copyInto(melInput, destinationOffset = CONTEXT_SAMPLES, startIndex = 0, endIndex = HOP_SAMPLES)

        // Advance left context to the trailing 480 samples of this hop
        remainder.copyInto(
            destination = rawContext,
            destinationOffset = 0,
            startIndex = HOP_SAMPLES - CONTEXT_SAMPLES,
            endIndex = HOP_SAMPLES,
        )

        // 2. Run melspectrogram.onnx and apply openWakeWord transform (x / 10 + 2)
        val rawMelFrames = melRunner.compute(melInput)
        for (frame in rawMelFrames) {
            val dst = melRing[melWriteIdx]
            val bins = minOf(frame.size, MEL_BINS)
            for (b in 0 until bins) {
                dst[b] = frame[b] / 10.0f + 2.0f
            }
            melWriteIdx = (melWriteIdx + 1) % MEL_WINDOW_FRAMES
        }

        // 3. Build chronological [76, 32] mel window view -> run embedding_model.onnx
        for (i in 0 until MEL_WINDOW_FRAMES) {
            melWindowView[i] = melRing[(melWriteIdx + i) % MEL_WINDOW_FRAMES]
        }
        val embedding = embeddingRunner.compute(melWindowView)
        val embDst = embeddingRing[embWriteIdx]
        embedding.copyInto(embDst, destinationOffset = 0, startIndex = 0, endIndex = minOf(embedding.size, EMBEDDING_DIM))
        embWriteIdx = (embWriteIdx + 1) % EMBEDDING_WINDOW_FRAMES

        // 4. Build chronological [16, 96] embedding window view -> run classifier
        for (i in 0 until EMBEDDING_WINDOW_FRAMES) {
            embeddingWindowView[i] = embeddingRing[(embWriteIdx + i) % EMBEDDING_WINDOW_FRAMES]
        }
        return classifierRunner.predict(embeddingWindowView)
    }
}
