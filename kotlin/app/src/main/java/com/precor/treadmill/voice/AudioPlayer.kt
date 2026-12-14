package com.precor.treadmill.voice

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import android.os.Build
import android.os.Process
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import java.io.ByteArrayOutputStream
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Audio player for 24kHz mono PCM16 from Gemini Live.
 *
 * Single persistent playback thread (producer-consumer). All AudioTrack
 * operations happen on the playback thread only — no cross-thread races.
 * Uses non-blocking writes so the thread can respond to flush() instantly.
 */
class AudioPlayer(
    private val sampleRate: Int = 24000,
    private val onPlaybackStart: (() -> Unit)? = null,
    private val onPlaybackEnd: (() -> Unit)? = null,
) {
    companion object {
        private const val TAG = "AudioPlayer"
        private const val BATCH_MIN_BYTES = 9600  // 200ms at 24kHz mono PCM16
        internal const val MAX_QUEUE_SECONDS = 120
        private const val PREBUFFER_MS = 150
        const val FULL_GAIN = 1.0f
        const val DUCKED_GAIN = 0.16f

        internal fun maxQueueBytes(sampleRate: Int): Int = sampleRate * 2 * MAX_QUEUE_SECONDS

        internal fun canAdmit(queuedBytes: Int, incomingBytes: Int, limitBytes: Int): Boolean =
            queuedBytes.toLong() + incomingBytes.toLong() <= limitBytes.toLong()
    }

    private data class QueuedChunk(
        val epoch: Long,
        val bytes: ByteArray,
    )

    private val queueLock = Any()
    private val queue = ArrayDeque<QueuedChunk>()
    @Volatile private var audioTrack: AudioTrack? = null
    private var playbackThread: Thread? = null
    private val queuedBytes = AtomicInteger(0)
    private val firstEnqueueMs = AtomicLong(0)
    private val maxQueueBytes = maxQueueBytes(sampleRate)

    private val threadRunning = AtomicBoolean(false)
    @Volatile private var released = false

    // Flush signal & monotonic epoch (all queue mutations + epoch checks guarded by leaf queueLock;
    // never held across AudioTrack.write or Thread.sleep) so Turn 2 chunks enqueued right after
    // flush() are never dropped, reordered, or miscounted.
    private val flushRequested = AtomicBoolean(false)
    private val flushEpoch = AtomicLong(0L)

    private val sessionActive = AtomicBoolean(false)
    private val activelyOutputting = AtomicBoolean(false)
    @Volatile private var ducked = false
    private val lastPlaybackStartMs = AtomicLong(0L)

    /** True while Gemini TTS audio is actively playing or still queued in the playback buffer. */
    val isAudioPlaying: Boolean
        get() = sessionActive.get() || queuedBytes.get() > 0

    /**
     * True while speech audio is actively writing or within 250 ms of the final written sample
     * (excludes the 1.5 s AudioTrack keep-warm tail so post-reply follow-up speech isn't gated).
     */
    val isActivelyOutputtingAudio: Boolean
        get() = activelyOutputting.get() || queuedBytes.get() > 0

    /** True while speaker playback is soft-ducked to [DUCKED_GAIN] during tentative local barge-in. */
    val isDucked: Boolean
        get() = ducked

    /** Monotonic [SystemClock.elapsedRealtime] when physical AudioTrack output began for the active turn, or 0. */
    val currentPlaybackStartElapsedMs: Long
        get() = if (activelyOutputting.get()) lastPlaybackStartMs.get() else 0L

    /** Non-destructively lowers or restores speaker gain without dropping buffered audio chunks. */
    fun setDucked(duck: Boolean) {
        ducked = duck
        runCatching {
            audioTrack?.setVolume(if (duck) DUCKED_GAIN else FULL_GAIN)
        }
    }

    private fun ensureTrack(): AudioTrack {
        audioTrack?.let { return it }

        val minBuffer = AudioTrack.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )

        val bufSize = maxOf(minBuffer, sampleRate * 2 * 2)  // 2 seconds
        Log.d(TAG, "AudioTrack: minBuffer=${minBuffer}B, bufSize=${bufSize}B")

        val track = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .build()
            )
            .setBufferSizeInBytes(bufSize)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()

        audioTrack = track
        return track
    }

    /**
     * Write all of [data] to [track] using non-blocking writes.
     * Checks [flushRequested] between retries so we never get stuck.
     */
    private fun writeAll(track: AudioTrack, data: ByteArray): Boolean {
        var offset = 0
        while (offset < data.size && !flushRequested.get()) {
            val written = track.write(data, offset, data.size - offset, AudioTrack.WRITE_NON_BLOCKING)
            if (written > 0) {
                offset += written
            } else if (written == 0) {
                // Buffer full — wait briefly, then retry (checking flush flag)
                Thread.sleep(5)
            } else {
                Log.e(TAG, "AudioTrack.write error: $written")
                return false
            }
        }
        return !flushRequested.get()
    }

    private fun ensureThread() {
        if (!threadRunning.compareAndSet(false, true)) return
        playbackThread = Thread({
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
            val track = ensureTrack()
            Log.d(TAG, "Playback thread started")

            while (!released) {
                // Wait for audio to arrive
                val hasWork = synchronized(queueLock) { queue.isNotEmpty() }
                if (!hasWork) {
                    Thread.sleep(5)
                    continue
                }

                // New playback session — discard any pre-flush chunks, then pre-buffer & play
                val sessionEpoch: Long = synchronized(queueLock) {
                    val ep = flushEpoch.get()
                    drainStaleChunksLocked(ep)
                    if (queue.isEmpty()) {
                        flushRequested.set(false)
                        -1L
                    } else {
                        flushRequested.set(false)
                        ep
                    }
                }
                if (sessionEpoch < 0L) continue

                val prebufferBytes = sampleRate * 2 * PREBUFFER_MS / 1000
                var waited = 0
                while (queuedBytes.get() < prebufferBytes && waited < 1000 && !flushRequested.get() && flushEpoch.get() == sessionEpoch) {
                    Thread.sleep(10)
                    waited += 10
                }

                if (flushRequested.get() || flushEpoch.get() != sessionEpoch) {
                    synchronized(queueLock) {
                        drainStaleChunksLocked(flushEpoch.get())
                        flushRequested.set(false)
                    }
                    continue
                }

                val sinceFirstEnqueue = SystemClock.elapsedRealtime() - firstEnqueueMs.get()
                Log.d(TAG, "Pre-buffer: waited=${waited}ms, queued=${queuedBytes.get()}B")
                Log.i("VoiceTiming", "PLAYER_PLAY_START: ${sinceFirstEnqueue}ms after first enqueue (prebuf waited ${waited}ms)")

                val underrunsBefore = if (Build.VERSION.SDK_INT >= 24) track.underrunCount else -1
                runCatching { track.setVolume(if (ducked) DUCKED_GAIN else FULL_GAIN) }
                lastPlaybackStartMs.set(SystemClock.elapsedRealtime())
                track.play()
                sessionActive.set(true)
                activelyOutputting.set(true)
                onPlaybackStart?.invoke()

                val accumulator = ByteArrayOutputStream(BATCH_MIN_BYTES * 2)
                var emptyMs = 0
                var bytesWritten = 0L
                var writesCount = 0

                // Drain loop — plays until queue empties or flush requested; never pops chunks from a newer epoch
                while (!flushRequested.get() && flushEpoch.get() == sessionEpoch) {
                    var queueEmptyAfterPop = false
                    val item: QueuedChunk? = synchronized(queueLock) {
                        if (flushRequested.get() || flushEpoch.get() != sessionEpoch) {
                            null
                        } else {
                            drainStaleChunksLocked(sessionEpoch)
                            val head = queue.firstOrNull()
                            if (head != null && head.epoch == sessionEpoch) {
                                queue.removeFirst()
                                queuedBytes.addAndGet(-head.bytes.size)
                                queueEmptyAfterPop = queue.isEmpty()
                                head
                            } else {
                                queueEmptyAfterPop = true
                                null
                            }
                        }
                    }
                    if (item != null) {
                        activelyOutputting.set(true)
                        accumulator.write(item.bytes)
                        emptyMs = 0

                        if (accumulator.size() >= BATCH_MIN_BYTES || queueEmptyAfterPop) {
                            val batch = accumulator.toByteArray()
                            if (!writeAll(track, batch)) break  // flushed during write
                            bytesWritten += batch.size
                            writesCount++
                            accumulator.reset()
                        }
                    } else {
                        if (accumulator.size() > 0) {
                            val batch = accumulator.toByteArray()
                            if (!writeAll(track, batch)) break
                            bytesWritten += batch.size
                            writesCount++
                            accumulator.reset()
                        }
                        if (flushRequested.get() || flushEpoch.get() != sessionEpoch) break
                        Thread.sleep(10)
                        emptyMs += 10
                        if (emptyMs >= 250) activelyOutputting.set(false)
                        if (emptyMs >= 1500) break  // session done
                    }
                }

                // End of session — all AudioTrack ops on THIS thread only
                activelyOutputting.set(false)
                lastPlaybackStartMs.set(0L)
                ducked = false
                runCatching { track.setVolume(FULL_GAIN) }
                if (flushRequested.get() || flushEpoch.get() != sessionEpoch) {
                    track.pause()
                    track.flush()
                    track.stop()
                    synchronized(queueLock) {
                        drainStaleChunksLocked(flushEpoch.get())
                        flushRequested.set(false)
                    }
                    sessionActive.set(false)
                    Log.d(TAG, "Playback flushed (barge-in)")
                } else {
                    track.stop()
                    sessionActive.set(false)
                    val underrunsAfter = if (Build.VERSION.SDK_INT >= 24) track.underrunCount else -1
                    val audioDurMs = bytesWritten * 1000 / (sampleRate * 2)
                    val halUnderruns = if (underrunsBefore >= 0) underrunsAfter - underrunsBefore else -1
                    Log.d(TAG, "Playback done: $writesCount writes, ${bytesWritten}B (${audioDurMs}ms audio), HAL underruns=$halUnderruns")
                    onPlaybackEnd?.invoke()
                }
            }

            threadRunning.set(false)
            Log.d(TAG, "Playback thread exiting")
        }, "AudioPlayer").also { it.start() }
    }

    /** Removes only queued chunks stamped strictly before [minEpoch], preserving post-flush chunks in FIFO order. */
    private fun drainStaleChunksLocked(minEpoch: Long) {
        while (true) {
            val head = queue.firstOrNull() ?: break
            if (head.epoch >= minEpoch) break
            queue.removeFirst()
            queuedBytes.addAndGet(-head.bytes.size)
        }
    }

    internal fun drainStaleChunksBefore(minEpoch: Long) {
        synchronized(queueLock) {
            drainStaleChunksLocked(minEpoch)
        }
    }

    internal fun enqueueRawForTest(bytes: ByteArray) {
        synchronized(queueLock) {
            val epoch = flushEpoch.get()
            queue.addLast(QueuedChunk(epoch = epoch, bytes = bytes))
            queuedBytes.addAndGet(bytes.size)
        }
    }

    internal fun queuedByteCountForTest(): Int = queuedBytes.get()

    internal fun popChunkForEpochForTest(sessionEpoch: Long): ByteArray? = synchronized(queueLock) {
        if (flushRequested.get() || flushEpoch.get() != sessionEpoch) return@synchronized null
        drainStaleChunksLocked(sessionEpoch)
        val head = queue.firstOrNull()
        if (head != null && head.epoch == sessionEpoch) {
            queue.removeFirst()
            queuedBytes.addAndGet(-head.bytes.size)
            head.bytes
        } else {
            null
        }
    }

    internal fun flushWithoutTrackForTest() {
        ducked = false
        lastPlaybackStartMs.set(0L)
        synchronized(queueLock) {
            val newEpoch = flushEpoch.incrementAndGet()
            flushRequested.set(true)
            drainStaleChunksLocked(newEpoch)
        }
    }

    fun enqueue(pcmBase64: String) {
        val bytes = try {
            Base64.decode(pcmBase64, Base64.DEFAULT)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to decode audio chunk", e)
            return
        }

        val admitted = synchronized(queueLock) {
            if (!canAdmit(queuedBytes.get(), bytes.size, maxQueueBytes)) {
                false
            } else {
                val epoch = flushEpoch.get()
                if (!sessionActive.get() && queue.isEmpty()) {
                    firstEnqueueMs.set(SystemClock.elapsedRealtime())
                    Log.i("VoiceTiming", "PLAYER_FIRST_ENQUEUE: ${bytes.size}B (${bytes.size * 1000 / (sampleRate * 2)}ms audio)")
                }
                queue.addLast(QueuedChunk(epoch = epoch, bytes = bytes))
                queuedBytes.addAndGet(bytes.size)
                true
            }
        }
        if (!admitted) {
            Log.w(TAG, "Queue overflow (${queuedBytes.get()}B), dropping chunk")
            return
        }
        ensureThread()
    }

    /** Flush all queued and playing audio (barge-in). Returns immediately without wiping newer post-flush chunks. */
    fun flush() {
        ducked = false
        lastPlaybackStartMs.set(0L)
        runCatching { audioTrack?.setVolume(FULL_GAIN) }
        synchronized(queueLock) {
            val newEpoch = flushEpoch.incrementAndGet()
            // Signal the playback thread — it handles all AudioTrack ops
            flushRequested.set(true)
            // Drain only chunks from before newEpoch so fast post-flush enqueues survive intact in FIFO order
            drainStaleChunksLocked(newEpoch)
        }
    }

    fun release() {
        released = true
        flush()
        playbackThread?.join(2000)
        playbackThread = null
        audioTrack?.release()
        audioTrack = null
    }
}
