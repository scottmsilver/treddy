package com.precor.treadmill.voice

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import java.io.BufferedOutputStream
import java.io.File
import java.io.FileOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * Captures 16kHz mono PCM16 audio from the microphone and emits
 * base64-encoded chunks via callback.
 *
 * Supports a pre-warm lifecycle: warmUp() creates AudioRecord + AEC
 * without starting capture, so start() is near-instant.
 */
class AudioCapture(
    @Volatile
    private var onAudioChunk: ((pcmBase64: String) -> Unit)? = null,
) {
    companion object {
        private const val TAG = "AudioCapture"
        private const val SAMPLE_RATE = 16000
        private const val CHANNEL_CONFIG = AudioFormat.CHANNEL_IN_MONO
        private const val AUDIO_FORMAT = AudioFormat.ENCODING_PCM_16BIT
        private const val BUFFER_SIZE_SAMPLES = 2048  // 128ms @ 16kHz (was 4096/256ms)
        private const val SILENCE_RMS_THRESHOLD = 800   // PCM16 amplitude; speech is typically 2000+
        private const val SILENCE_CHUNKS_REQUIRED = 2    // consecutive silent chunks before "went silent"
    }

    private var audioRecord: AudioRecord? = null
    private var echoCanceler: AcousticEchoCanceler? = null
    private var captureThread: Thread? = null
    private val dispatchLock = Any()
    @Volatile
    private var isRecording = false
    @Volatile
    private var onRawPcmChunk: ((pcmBytes: ByteArray, length: Int) -> Unit)? = null

    val isCapturing: Boolean get() = isRecording

    // Speech/silence tracking — timestamps accessible from GeminiLiveClient
    @Volatile
    var lastSpeechMs: Long = 0L          // last time speech was detected
        private set
    @Volatile
    var silenceStartMs: Long = 0L        // when speech→silence transition happened
        private set
    @Volatile
    var isSpeaking: Boolean = false       // currently above threshold
        private set

    /** Set before start() to save raw PCM to a file for offline replay testing. */
    var recordingPath: String? = null
    private var activeRecordingPath: String? = null
    private var recordingStream: BufferedOutputStream? = null
    private var recordedBytesWritten: Int = 0
    private val voiceAudioFilter = VoiceAudioFilter()
    private val liveSpeechGate = LiveSpeechGate()

    /** Optional callback invoked if AudioRecord.read() returns a fatal negative error (e.g. ERROR_DEAD_OBJECT). */
    @Volatile
    var onCaptureError: ((errorCode: Int) -> Unit)? = null

    /** Optional neural speech-probability scorer (e.g. dedicated SileroVadDetector) confined to capture thread. */
    @Volatile
    var speechProbabilityProvider: ((pcmBytes: ByteArray, length: Int) -> Float?)? = null

    /** Optional reset hook for [speechProbabilityProvider] called on session start/reset. */
    @Volatile
    var speechProbabilityReset: (() -> Unit)? = null

    /** Returns true while Treddy's assistant TTS is actively speaking (tightens barge-in gate). */
    @Volatile
    var assistantSpeakingProvider: (() -> Boolean)? = null

    /** Monotonic speaking-turn token so cross-thread local barge-in callbacks cannot flush a newer turn. */
    @Volatile
    var speakingTurnEpochProvider: (() -> Long)? = null

    /** Returns milliseconds elapsed since physical speaker playback began for the active turn, or Long.MAX_VALUE. */
    @Volatile
    var msSinceSpeakerStartProvider: (() -> Long)? = null

    /** Returns true when background video/podcast media was detected for the current session. */
    @Volatile
    var backgroundMediaActiveProvider: (() -> Boolean)? = null

    /** Optional callback invoked outside [dispatchLock] when local soft-ducking turns on or off during playback. */
    @Volatile
    var onLocalDuckChanged: ((turnEpoch: Long, ducked: Boolean) -> Unit)? = null

    /** Optional callback invoked outside [dispatchLock] when sustained local barge-in fallback flush fires. */
    @Volatile
    var onLocalBargeIn: ((turnEpoch: Long) -> Unit)? = null

    /** Optional callback invoked outside [dispatchLock] when local speech gate confirms real user speech. */
    @Volatile
    var onUserSpeechObserved: (() -> Unit)? = null

    /** Optional callback invoked outside [dispatchLock] with idle (wake-word) speech samples for background-media detection. */
    @Volatile
    var onIdleSpeechSample: ((nowMs: Long, speechProb: Float, postFilterRms: Int) -> Unit)? = null

    private var lastEmittedDucked = false
    private var lastEmittedDuckEpoch = Long.MIN_VALUE

    /** Optional cleanup hook invoked during [release] (e.g. closing dedicated SileroVadDetector). */
    @Volatile
    var onReleaseHook: (() -> Unit)? = null

    fun updateCallback(cb: ((String) -> Unit)?) {
        synchronized(dispatchLock) {
            onAudioChunk = cb
            if (cb != null) {
                maybeOpenDebugRecordingLocked(consumeArmedOneShot = true)
            } else if (recordingPath == null) {
                closeDebugRecordingLocked(reason = "live session ended")
            }
        }
    }

    fun setRawPcmCallback(cb: ((ByteArray, Int) -> Unit)?) {
        synchronized(dispatchLock) {
            onRawPcmChunk = cb
        }
    }

    /**
     * Atomically switches from raw wake-word PCM tapping to Gemini Live streaming between
     * consecutive AudioRecord chunks: detaches [onRawPcmChunk], runs [onAtomicBoundary]
     * (e.g. draining the pre-roll ring buffer into PendingAudioBuffer), resets speech
     * tracking, and installs [geminiCallback] so zero 128 ms chunks are lost or duplicated.
     */
    fun handoffRawTapToGemini(
        onAtomicBoundary: () -> Unit,
        geminiCallback: (String) -> Unit,
    ) {
        synchronized(dispatchLock) {
            onRawPcmChunk = null
            onAtomicBoundary()
            resetSpeechTrackingLocked()
            maybeOpenDebugRecordingLocked(consumeArmedOneShot = true)
            onAudioChunk = geminiCallback
        }
    }

    /** Resets speech/silence tracking without stopping the live microphone stream. */
    fun resetSpeechTracking() {
        synchronized(dispatchLock) {
            resetSpeechTrackingLocked()
        }
    }

    private fun resetSpeechTrackingLocked() {
        lastSpeechMs = 0L
        silenceStartMs = 0L
        isSpeaking = false
        lastEmittedDucked = false
        lastEmittedDuckEpoch = Long.MIN_VALUE
        voiceAudioFilter.reset()
        liveSpeechGate.reset()
        runCatching { speechProbabilityReset?.invoke() }
    }

    private fun maybeOpenDebugRecordingLocked(consumeArmedOneShot: Boolean) {
        if (recordingStream != null) return
        val path = recordingPath ?: if (consumeArmedOneShot) {
            VoiceAudioFilterConfig.consumeNextSessionRawCapture()
        } else {
            null
        } ?: return
        try {
            val file = File(path)
            file.parentFile?.mkdirs()
            recordingStream = BufferedOutputStream(FileOutputStream(file))
            activeRecordingPath = path
            recordedBytesWritten = 0
            Log.i(TAG, "Recording raw PCM (max 30s) to: $path")
        } catch (e: Exception) {
            Log.e(TAG, "Failed to open recording file: $path", e)
        }
    }

    private fun closeDebugRecordingLocked(reason: String? = null) {
        recordingStream?.let { stream ->
            try {
                stream.flush()
                stream.close()
            } catch (_: Exception) {}
            val path = activeRecordingPath ?: recordingPath
            if (reason != null) {
                Log.i(TAG, "Recording $reason ($recordedBytesWritten B): $path")
            } else {
                Log.i(TAG, "Recording saved ($recordedBytesWritten B) to: $path")
            }
        }
        recordingStream = null
        activeRecordingPath = null
        recordedBytesWritten = 0
    }

    /** Pre-create AudioRecord + AEC without starting recording. Makes start() near-instant. */
    @SuppressLint("MissingPermission")
    fun warmUp(): Boolean {
        if (audioRecord != null) return true

        val minBufferSize = AudioRecord.getMinBufferSize(SAMPLE_RATE, CHANNEL_CONFIG, AUDIO_FORMAT)
        val bufferSize = maxOf(minBufferSize, BUFFER_SIZE_SAMPLES * 2)

        return try {
            val record = AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                SAMPLE_RATE,
                CHANNEL_CONFIG,
                AUDIO_FORMAT,
                bufferSize,
            )

            if (record.state != AudioRecord.STATE_INITIALIZED) {
                Log.e(TAG, "AudioRecord failed to initialize during warmUp")
                record.release()
                return false
            }

            if (AcousticEchoCanceler.isAvailable()) {
                echoCanceler = AcousticEchoCanceler.create(record.audioSessionId)?.also {
                    it.enabled = true
                    Log.d(TAG, "AcousticEchoCanceler enabled (warmUp)")
                }
            }

            audioRecord = record
            Log.d(TAG, "AudioRecord warmed up at ${SAMPLE_RATE}Hz")
            true
        } catch (e: Exception) {
            Log.e(TAG, "Failed to warm up AudioRecord", e)
            false
        }
    }

    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        if (isRecording) return true
        if (audioRecord == null && !warmUp()) return false

        val record = audioRecord ?: return false

        return try {
            synchronized(dispatchLock) {
                resetSpeechTrackingLocked()
                maybeOpenDebugRecordingLocked(consumeArmedOneShot = onAudioChunk != null)
            }
            isRecording = true
            record.startRecording()

            captureThread = Thread({
                val buffer = ByteArray(BUFFER_SIZE_SAMPLES * 2) // 2 bytes per sample
                val filteredBuffer = ByteArray(BUFFER_SIZE_SAMPLES * 2)
                val comfortBuffer = ByteArray(BUFFER_SIZE_SAMPLES * 2)
                var silentChunks = 0
                while (isRecording && !Thread.currentThread().isInterrupted) {
                    val bytesRead = record.read(buffer, 0, buffer.size)
                    if (bytesRead > 0) {
                        var callbackFailed = false
                        var outboundCallback: ((String) -> Unit)? = null
                        var outboundEncoded: String? = null
                        var bargeInCallback: ((Long) -> Unit)? = null
                        var bargeInTurnEpoch = 0L
                        var duckCallback: ((Long, Boolean) -> Unit)? = null
                        var duckTurnEpoch = 0L
                        var duckNextState = false
                        var speechObservedCallback: (() -> Unit)? = null
                        var idleSampleCallback: ((Long, Float, Int) -> Unit)? = null
                        var idleSampleNowMs = 0L
                        var idleSampleProb = 0f
                        var idleSampleRms = 0
                        synchronized(dispatchLock) {
                            // Bounded debug raw PCM capture (strict 30s cap; raw unfiltered waveform)
                            recordingStream?.let { stream ->
                                val remaining = VoiceAudioFilterConfig.MAX_DEBUG_CAPTURE_BYTES - recordedBytesWritten
                                if (remaining > 0) {
                                    val toWrite = minOf(bytesRead, remaining)
                                    runCatching { stream.write(buffer, 0, toWrite) }
                                    recordedBytesWritten += toWrite
                                    if (recordedBytesWritten >= VoiceAudioFilterConfig.MAX_DEBUG_CAPTURE_BYTES) {
                                        closeDebugRecordingLocked(reason = "cap reached (30s)")
                                    }
                                }
                            }

                            // Zero-copy raw PCM tap (used by native ONNX wake-word runner while IDLE;
                            // MUST remain raw unfiltered so hey_treddy.onnx v3 calibration is untouched)
                            onRawPcmChunk?.let { rawCb ->
                                try {
                                    rawCb(buffer, bytesRead)
                                } catch (e: Exception) {
                                    Log.e(TAG, "Error in onRawPcmChunk callback", e)
                                }
                            }

                            // Filter + neural speech-gate + Base64-encode ONLY when an active
                            // Gemini Live voice session is consuming audio.
                            val chunkCb = onAudioChunk
                            if (chunkCb != null) {
                                val filteredLen = voiceAudioFilter.processPcm16(
                                    src = buffer,
                                    length = bytesRead,
                                    dst = filteredBuffer,
                                )
                                val rms = computeRms(filteredBuffer, filteredLen)
                                val speechProb = runCatching {
                                    speechProbabilityProvider?.invoke(filteredBuffer, filteredLen)
                                }.getOrNull()
                                val assistantSpeaking = assistantSpeakingProvider?.invoke() == true
                                val turnEpoch = speakingTurnEpochProvider?.invoke() ?: 0L
                                val msSinceSpeakerStart = msSinceSpeakerStartProvider?.invoke() ?: Long.MAX_VALUE
                                val bgMediaActive = backgroundMediaActiveProvider?.invoke() == true
                                val gateEval = liveSpeechGate.evaluate(
                                    speechProb = speechProb,
                                    postFilterRms = rms,
                                    isAssistantSpeaking = assistantSpeaking,
                                    speakingTurnEpoch = turnEpoch,
                                    msSinceSpeakerOutputStart = msSinceSpeakerStart,
                                    backgroundMediaActive = bgMediaActive,
                                )
                                if (!assistantSpeaking) {
                                    if (lastEmittedDucked) {
                                        duckCallback = onLocalDuckChanged
                                        duckTurnEpoch = lastEmittedDuckEpoch
                                        duckNextState = false
                                        lastEmittedDucked = false
                                    }
                                } else {
                                    if (turnEpoch != lastEmittedDuckEpoch) {
                                        lastEmittedDucked = false
                                        lastEmittedDuckEpoch = turnEpoch
                                    }
                                    if (gateEval.shouldDuckLocalPlayback != lastEmittedDucked) {
                                        lastEmittedDucked = gateEval.shouldDuckLocalPlayback
                                        duckCallback = onLocalDuckChanged
                                        duckTurnEpoch = turnEpoch
                                        duckNextState = gateEval.shouldDuckLocalPlayback
                                    }
                                }
                                if (gateEval.triggerLocalBargeIn) {
                                    bargeInCallback = onLocalBargeIn
                                    bargeInTurnEpoch = turnEpoch
                                }
                                val now = SystemClock.elapsedRealtime()
                                if (gateEval.isRealUserSpeech) {
                                    if (!isSpeaking) {
                                        isSpeaking = true
                                        Log.i("VoiceTiming", "SPEECH_START: rms=$rms")
                                    }
                                    lastSpeechMs = now
                                    silentChunks = 0
                                    speechObservedCallback = onUserSpeechObserved
                                } else {
                                    silentChunks++
                                    if (isSpeaking && silentChunks >= SILENCE_CHUNKS_REQUIRED) {
                                        isSpeaking = false
                                        silenceStartMs = now
                                        Log.i("VoiceTiming", "SPEECH_END: silent after ${now - lastSpeechMs}ms, rms=$rms")
                                    }
                                }

                                val outboundBytes = if (gateEval.forwardFullVolume) {
                                    filteredBuffer
                                } else {
                                    LiveSpeechGate.attenuateComfortNoisePcm16(
                                        src = filteredBuffer,
                                        length = filteredLen,
                                        dst = comfortBuffer,
                                    )
                                    comfortBuffer
                                }
                                outboundEncoded = Base64.encodeToString(
                                    outboundBytes, 0, filteredLen, Base64.NO_WRAP
                                )
                                outboundCallback = chunkCb
                            } else {
                                silentChunks = 0
                                if (lastEmittedDucked) {
                                    duckCallback = onLocalDuckChanged
                                    duckTurnEpoch = lastEmittedDuckEpoch
                                    duckNextState = false
                                    lastEmittedDucked = false
                                }
                                val idleCb = onIdleSpeechSample
                                val vadProvider = speechProbabilityProvider
                                if (onRawPcmChunk != null && idleCb != null && vadProvider != null) {
                                    val filteredLen = voiceAudioFilter.processPcm16(
                                        src = buffer,
                                        length = bytesRead,
                                        dst = filteredBuffer,
                                    )
                                    val rms = computeRms(filteredBuffer, filteredLen)
                                    val prob = runCatching { vadProvider.invoke(filteredBuffer, filteredLen) }.getOrNull()
                                    if (prob != null && prob.isFinite()) {
                                        idleSampleCallback = idleCb
                                        idleSampleNowMs = SystemClock.elapsedRealtime()
                                        idleSampleProb = prob
                                        idleSampleRms = rms
                                    }
                                }
                            }
                        }
                        // Dispatch local ducking, barge-in, idle media sampling, and Gemini audio callback
                        // strictly OUTSIDE dispatchLock so dispatchLock remains a leaf lock.
                        idleSampleCallback?.let { onIdle ->
                            try {
                                onIdle(idleSampleNowMs, idleSampleProb, idleSampleRms)
                            } catch (e: Exception) {
                                Log.e(TAG, "Error in onIdleSpeechSample callback", e)
                            }
                        }
                        duckCallback?.let { onDuck ->
                            try {
                                onDuck(duckTurnEpoch, duckNextState)
                            } catch (e: Exception) {
                                Log.e(TAG, "Error in onLocalDuckChanged callback", e)
                            }
                        }
                        bargeInCallback?.let { onBargeIn ->
                            try {
                                onBargeIn(bargeInTurnEpoch)
                            } catch (e: Exception) {
                                Log.e(TAG, "Error in onLocalBargeIn callback", e)
                            }
                        }
                        speechObservedCallback?.let { onSpeech ->
                            try {
                                onSpeech()
                            } catch (e: Exception) {
                                Log.e(TAG, "Error in onUserSpeechObserved callback", e)
                            }
                        }
                        val cb = outboundCallback
                        val encoded = outboundEncoded
                        if (cb != null && encoded != null) {
                            try {
                                cb(encoded)
                            } catch (e: Exception) {
                                Log.e(TAG, "Error in onAudioChunk callback", e)
                                callbackFailed = true
                            }
                        }
                        if (callbackFailed) break
                    } else if (bytesRead < 0) {
                        Log.w(TAG, "AudioRecord.read() failed with error=$bytesRead; stopping dead capture")
                        isSpeaking = false
                        synchronized(dispatchLock) {
                            runCatching { record.stop() }
                            runCatching { record.release() }
                            if (audioRecord === record) {
                                audioRecord = null
                            }
                            runCatching { echoCanceler?.release() }
                            echoCanceler = null
                            isRecording = false
                        }
                        onCaptureError?.invoke(bytesRead)
                        break
                    }
                }
            }, "AudioCapture").also { it.start() }

            Log.d(TAG, "Recording started at ${SAMPLE_RATE}Hz")
            true
        } catch (e: Exception) {
            Log.e(TAG, "Failed to start recording", e)
            isRecording = false
            false
        }
    }

    /** Stop recording but keep AudioRecord + AEC alive for reuse. */
    fun stop() {
        isRecording = false
        isSpeaking = false
        // Stop AudioRecord FIRST so a blocking record.read() returns promptly
        // before joining the capture thread (avoids a 2s stall on every stop).
        runCatching { audioRecord?.stop() }
        captureThread?.let { thread ->
            thread.join(500)
            if (thread.isAlive) {
                Log.w(TAG, "Capture thread did not exit, interrupting")
                thread.interrupt()
            }
        }
        captureThread = null
        synchronized(dispatchLock) {
            closeDebugRecordingLocked()
        }
        Log.d(TAG, "Recording stopped (AudioRecord kept for reuse)")
    }

    /** Compute RMS amplitude of PCM16 LE samples. */
    private fun computeRms(buffer: ByteArray, bytesRead: Int): Int {
        val shortBuf = ByteBuffer.wrap(buffer, 0, bytesRead)
            .order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        var sumSquares = 0L
        val count = shortBuf.remaining()
        for (i in 0 until count) {
            val sample = shortBuf.get(i).toLong()
            sumSquares += sample * sample
        }
        return if (count > 0) kotlin.math.sqrt(sumSquares.toDouble() / count).toInt() else 0
    }

    /** Fully release all resources. Call when done with this capture instance. */
    fun release() {
        stop()
        synchronized(dispatchLock) {
            runCatching { onReleaseHook?.invoke() }
            onReleaseHook = null
            speechProbabilityProvider = null
            speechProbabilityReset = null
            assistantSpeakingProvider = null
            speakingTurnEpochProvider = null
            onLocalBargeIn = null
        }
        echoCanceler?.let {
            try { it.release() } catch (_: Exception) {}
        }
        echoCanceler = null
        audioRecord?.let {
            try { it.release() } catch (_: Exception) {}
        }
        audioRecord = null
        Log.d(TAG, "AudioCapture released")
    }
}
