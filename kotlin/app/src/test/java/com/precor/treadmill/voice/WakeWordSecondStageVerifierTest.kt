package com.precor.treadmill.voice

import com.precor.treadmill.WakeWordActivationPolicy
import com.precor.treadmill.WakeWordSensitivity
import com.precor.treadmill.voice.system1.ManagedSherpaStreamingStt
import com.precor.treadmill.voice.system1.SherpaStreamBackend
import com.precor.treadmill.voice.system1.StreamingSttEngine
import com.precor.treadmill.voice.system1.System1Decision
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import com.precor.treadmill.voice.system1.VadEvent
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

class WakeWordSecondStageVerifierTest {

    @Test
    fun `high confidence detections at or above 0_96 bypass Stage 2 with zero STT work`() = runBlocking {
        val peekCalls = AtomicInteger(0)
        val sttCalls = AtomicInteger(0)

        for (score in listOf(0.96f, 0.975f, 0.9999f)) {
            val res = WakeWordSecondStageVerifier.verify(
                score = score,
                peekPreRoll = {
                    peekCalls.incrementAndGet()
                    listOf(ByteArray(4096))
                },
                transcribe = { _, _ ->
                    sttCalls.incrementAndGet()
                    "THE WEATHER TODAY"
                },
                clockMs = { 1_000L },
            )
            assertTrue("Score $score must bypass and accept", res.accepted)
            assertEquals(Stage2Decision.BYPASS_HIGH_CONFIDENCE, res.decision)
            assertEquals(0L, res.elapsedMs)
        }
        assertEquals("Bypass must never read preRoll", 0, peekCalls.get())
        assertEquals("Bypass must never invoke STT", 0, sttCalls.get())
    }

    @Test
    fun `borderline spikes accept empirically calibrated Hey Treddy variants and reject TV chatter`() = runBlocking {
        val acceptedTranscripts = listOf(
            "HEY TREADY",
            "HAY TREADY",
            "HE TREADY",
            "HATREDDY",
            "Y TREDDY",
            "Y TRADDY",
            "Y TREATY",
            "Y TEDDY",
            "DY HATE READY",
            "DY HAT READY",
            "Y TREBBY",
            "Y TRENN",
            "Y TRELI",
            "HEY TREADY GO FASTER",
            "KATE REDDY",
            "HERE TREADY",
            "DY",
            "DIE",
            "DDY PAWS",
        )
        for (txt in acceptedTranscripts) {
            val res = WakeWordSecondStageVerifier.verify(
                score = 0.933f,
                peekPreRoll = { listOf(ByteArray(4096)) },
                transcribe = { _, _ -> txt },
                clockMs = { 5_000L },
            )
            assertTrue("Expected Stage 2 ACCEPT for '$txt' (got $res)", res.accepted)
            assertEquals(Stage2Decision.ACCEPTED, res.decision)
        }

        // Quiet pre-roll (< 0.025f RMS): blank and short non-wake transcripts on borderline spikes are REJECTED
        val blankRes = WakeWordSecondStageVerifier.verify(
            score = 0.933f,
            peekPreRoll = { listOf(ByteArray(4096)) },
            transcribe = { _, _ -> "   " },
            clockMs = { 5_000L },
        )
        assertFalse("Blank STT on quiet borderline spike must be rejected", blankRes.accepted)
        assertEquals(Stage2Decision.REJECTED, blankRes.decision)
        assertEquals("quiet_blank_rejected", blankRes.matchReason)

        for (shortNonWake in listOf("A", "I", "NO", "UH", "OK")) {
            val shortRes = WakeWordSecondStageVerifier.verify(
                score = 0.933f,
                peekPreRoll = { listOf(ByteArray(4096)) },
                transcribe = { _, _ -> shortNonWake },
                clockMs = { 5_000L },
            )
            assertFalse("Short non-wake '$shortNonWake' must be rejected", shortRes.accepted)
            assertEquals(Stage2Decision.REJECTED, shortRes.decision)
            assertEquals("short_non_wake", shortRes.matchReason)
        }

        val rejectedTvChatter = listOf(
            "I bought a treadmill",
            "a good idea",
            "a idea",
            "a red book",
            "a tree in the yard",
            "a trade deal",
            "he read the news",
            "he tried to read a red book",
            "he added two cups",
            "he edited the file",
            "HE'S ONLY BEEN THERE FOR TWO MONTHS",
            "THE QUEEN",
            "S PRINCESS",
            "BOTH FOR A COUNTRY WHERE THEY HAD",
            "ALREADY DONE WITH THAT",
            "HEY THERE HOW ARE YOU",
            "WHAT DO YOU THINK ABOUT IT",
            "HAS BEEN SO VIOLENT",
            "IN HIS DISTRESS IN HIS EYES",
            "Y MADE A BIG MISTAKE",
            "D TO THE SCOUT THE",
            "THE WEATHER TODAY IS SUNNY",
        )
        for (txt in rejectedTvChatter) {
            val res = WakeWordSecondStageVerifier.verify(
                score = 0.933f,
                peekPreRoll = { listOf(ByteArray(4096)) },
                transcribe = { _, _ -> txt },
                clockMs = { 5_000L },
            )
            assertFalse("Expected Stage 2 REJECT for TV chatter '$txt' (got $res)", res.accepted)
            assertEquals(Stage2Decision.REJECTED, res.decision)
            assertEquals("non_wake_speech", res.matchReason)
            assertEquals(txt.length, res.transcriptLength)
        }
    }

    @Test
    fun `Stage 2 fails open cleanly when STT unavailable, preRoll empty, timed out cooperatively, or throws, and propagates cancellation`() = runBlocking {
        // STT unavailable
        val unavail = WakeWordSecondStageVerifier.verify(
            score = 0.93f,
            peekPreRoll = { listOf(ByteArray(4096)) },
            transcribe = null,
            clockMs = { 1_000L },
        )
        assertTrue(unavail.accepted)
        assertEquals(Stage2Decision.FAIL_OPEN_UNAVAILABLE, unavail.decision)

        // Empty pre-roll
        val empty = WakeWordSecondStageVerifier.verify(
            score = 0.93f,
            peekPreRoll = { emptyList() },
            transcribe = { _, _ -> "THE QUEEN" },
            clockMs = { 1_000L },
        )
        assertTrue(empty.accepted)
        assertEquals(Stage2Decision.FAIL_OPEN_UNAVAILABLE, empty.decision)

        // Exception in STT -> fail-open
        val errored = WakeWordSecondStageVerifier.verify(
            score = 0.93f,
            peekPreRoll = { listOf(ByteArray(4096)) },
            transcribe = { _, _ -> throw RuntimeException("JNI error") },
            clockMs = { 1_000L },
        )
        assertTrue(errored.accepted)
        assertEquals(Stage2Decision.FAIL_OPEN_ERROR, errored.decision)

        // Cooperative timeout inside blocking decode loop aborts promptly without waiting out full 1000 ms!
        val decodeSteps = AtomicInteger(0)
        val fakeClock = AtomicLong(1_000L)
        val timedOut = WakeWordSecondStageVerifier.verify(
            score = 0.93f,
            peekPreRoll = { listOf(ByteArray(4096)) },
            transcribe = { _, isCancelled ->
                var steps = 0
                while (steps < 100 && !isCancelled()) {
                    steps++
                    decodeSteps.incrementAndGet()
                    fakeClock.addAndGet(20L) // simulate 20 ms per decode frame
                }
                ""
            },
            timeoutMs = 100L,
            dispatcher = Dispatchers.IO,
            clockMs = { fakeClock.get() },
        )
        assertTrue(timedOut.accepted)
        assertEquals(Stage2Decision.FAIL_OPEN_TIMEOUT, timedOut.decision)
        assertTrue("Cooperative isCancelled must stop decode loop around deadline (steps=${decodeSteps.get()})", decodeSteps.get() <= 6)

        // Coroutine cancellation (e.g. onPause) MUST propagate CancellationException deterministically
        var sawCancellation = false
        try {
            WakeWordSecondStageVerifier.verify(
                score = 0.93f,
                peekPreRoll = { throw CancellationException("onPause") },
                transcribe = { _, _ -> "HEY TREADY" },
                clockMs = { 1_000L },
            )
        } catch (_: CancellationException) {
            sawCancellation = true
        }
        assertTrue("CancellationException from peekPreRoll must propagate cleanly", sawCancellation)

        // External job cancellation mid-decode also signals isCancelled() and propagates CancellationException
        val enteredDecode = CompletableDeferred<Unit>()
        val sawCancelledInsideDecode = CompletableDeferred<Boolean>()
        var propagatedCancel = false
        val job = launch(Dispatchers.Default) {
            try {
                WakeWordSecondStageVerifier.verify(
                    score = 0.93f,
                    peekPreRoll = { listOf(ByteArray(4096)) },
                    transcribe = { _, isCancelled ->
                        enteredDecode.complete(Unit)
                        val deadline = System.nanoTime() + 1_000_000_000L
                        while (!isCancelled() && System.nanoTime() < deadline) {
                            Thread.sleep(5)
                        }
                        sawCancelledInsideDecode.complete(isCancelled())
                        ""
                    },
                    timeoutMs = 5_000L,
                    dispatcher = Dispatchers.IO,
                    clockMs = { 1_000L },
                )
            } catch (_: CancellationException) {
                propagatedCancel = true
            }
        }
        enteredDecode.await()
        job.cancel()
        job.join()
        assertTrue("isCancelled() must flip true on coroutine cancel", sawCancelledInsideDecode.await())
        assertTrue("CancellationException must propagate out of verify()", propagatedCancel)
    }

    @Test
    fun `PreRollAudioBuffer peekRecent is non-destructive and preserves audio for accepted wakes`() {
        val buf = PreRollAudioBuffer(maxChunks = 16)
        for (i in 1..14) {
            buf.push(byteArrayOf(i.toByte(), (i + 100).toByte()), timestampMs = i * 128L)
        }
        assertEquals(14, buf.size())

        val peeked = buf.peekRecent(WakeWordSecondStageVerifier.STAGE2_PRE_ROLL_CHUNKS)
        assertEquals(12, peeked.size)
        assertEquals(3.toByte(), peeked.first()[0])
        assertEquals(14.toByte(), peeked.last()[0])

        // Buffer must remain completely untouched after peekRecent()
        assertEquals("peekRecent must be non-destructive", 14, buf.size())
        val drained = buf.drainRecent(PreRollAudioBuffer.DIRECT_WAKE_CHUNKS)
        assertEquals(3, drained.size)
        assertEquals(12.toByte(), drained.first()[0])
        assertEquals(14.toByte(), drained.last()[0])
        assertEquals(0, buf.size())
    }

    @Test
    fun `ManagedSherpaStreamingStt transcribeOneShot uses fresh temporary stream without disturbing live stream and is safe after close`() {
        var nextId = 0
        val created = mutableListOf<Int>()
        val released = mutableListOf<Int>()
        val inputFinishedStreams = mutableListOf<Int>()
        val resetStreams = mutableListOf<Int>()

        val backend = object : SherpaStreamBackend<Int> {
            override fun createStream(): Int = (++nextId).also { created.add(it) }
            override fun acceptWaveform(stream: Int, samples: FloatArray, sampleRate: Int) {}
            override fun inputFinished(stream: Int) { inputFinishedStreams.add(stream) }
            override fun isReady(stream: Int): Boolean = false
            override fun decode(stream: Int) {}
            override fun getResultText(stream: Int): String = if (stream == 1) "live utterance" else "HAY TREADY"
            override fun reset(stream: Int) { resetStreams.add(stream) }
            override fun releaseStream(stream: Int) { released.add(stream) }
            override fun releaseRecognizer() {}
        }

        val stt = ManagedSherpaStreamingStt(backend)
        assertEquals(listOf(1), created)

        // Start a live utterance on stream #1
        stt.beginUtterance()
        stt.acceptPcm16(ByteArray(320), 320)

        // One-shot Stage 2 decode creates temporary stream #2, warms + resets + inputFinished, and releases #2
        val oneShot = stt.transcribeOneShot(listOf(ByteArray(4096), ByteArray(4096)))
        assertEquals("HAY TREADY", oneShot)
        assertEquals(listOf(1, 2), created)
        assertEquals(listOf(2), inputFinishedStreams)
        assertEquals("Temporary stream #2 must be released immediately in finally", listOf(2), released)

        // Live utterance on stream #1 is still completely intact!
        assertEquals("live utterance", stt.finishUtterance())
        assertEquals("Live stream #1 must remain warm and unreleased", listOf(2), released)

        // After close(), transcribeOneShot returns "" cleanly without creating or touching native streams
        stt.close()
        assertEquals(listOf(2, 1), released)
        assertEquals("", stt.transcribeOneShot(listOf(ByteArray(4096))))
        assertEquals("Closed STT must never create new streams", listOf(1, 2), created)
    }

    @Test
    fun `post_wake_silence_timeout waits full 5000ms and emits DismissSession without escalating to Gemini Live`() {
        assertEquals(5_000L, System1UtteranceEngine.POST_WAKE_NO_SPEECH_TIMEOUT_MS)
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable: Boolean = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = ""
            override fun finishUtterance(): String = ""
            override fun reset() {}
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> listOf(VadEvent.SILENCE) },
            vadReset = {},
            stt = fakeStt,
            router = null,
        )

        engine.beginPostWakeCapture(nowMs = 10_000L, preRollChunks = listOf(byteArrayOf(1, 2)))
        // At 1,200 ms and 4,999 ms with silence: still listening (gives user 5.0 s to speak)
        assertNull(engine.checkPostWakeTimeout(11_200L))
        assertNull(engine.checkPostWakeTimeout(14_999L))
        assertTrue(engine.isPostWakeActive)

        // At 5,000 ms with zero speech onset -> DismissSession (NEVER EscalateToSystem2!)
        val result = engine.checkPostWakeTimeout(15_000L)
        assertNotNull(result)
        assertEquals(System1Decision.DismissSession("post_wake_silence_timeout"), result!!.decision)
        assertTrue(result.utterancePcmChunks.isEmpty())
        assertFalse(engine.isPostWakeActive)
    }

    @Test
    fun `WakeWordActivationPolicy onStage2Rejected enforces brief 600ms cooldown then cleanly re-arms`() {
        val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
        policy.onListeningStarted(nowMs = 1_000L)
        // Flush 2 quiet frames
        assertFalse(policy.shouldActivate(0.05f, 1_100L))
        assertFalse(policy.shouldActivate(0.05f, 1_200L))
        // Trigger borderline 2-frame spike (0.83 -> 0.93)
        assertFalse(policy.shouldActivate(0.83f, 1_400L))
        assertTrue(policy.shouldActivate(0.93f, 1_480L))

        // Stage 2 rejects -> stop listening, record rejection at t=1_650, restart listening at t=1_660
        policy.onListeningStopped()
        policy.onStage2Rejected(nowMs = 1_650L)
        policy.onListeningStarted(nowMs = 1_660L)

        // Flush 2 frames during cooldown (t=1_750, t=1_850) -> elevated burst at t=2_000..2_080 (< 1650+600=2250) MUST be suppressed
        assertFalse(policy.shouldActivate(0.05f, 1_750L))
        assertFalse(policy.shouldActivate(0.05f, 1_850L))
        assertFalse(policy.shouldActivate(0.95f, 2_000L))
        assertFalse(policy.shouldActivate(0.98f, 2_080L))

        // After cooldown (t >= 2_250) + quiet baseline, genuine Hey Treddy activates immediately (no 3s backoff!)
        assertFalse(policy.shouldActivate(0.05f, 2_300L))
        assertFalse(policy.shouldActivate(0.98f, 2_400L))
        assertTrue(policy.shouldActivate(0.85f, 2_480L))
        // Streak peak (0.98) is preserved across a 0.98 -> 0.85 activation so Stage 2 bypasses at 0 ms!
        assertEquals(0.98f, policy.lastActivationPeakScore(), 1e-5f)
    }

    @Test
    fun `ManagedSherpaStreamingStt transcribeOneShot checks isCancelled cooperatively between decode steps and still releases temp stream`() {
        var nextId = 0
        val released = mutableListOf<Int>()
        var decodeCalls = 0
        val backend = object : SherpaStreamBackend<Int> {
            override fun createStream(): Int = ++nextId
            override fun acceptWaveform(stream: Int, samples: FloatArray, sampleRate: Int) {}
            override fun inputFinished(stream: Int) {}
            override fun isReady(stream: Int): Boolean = stream == 2 && decodeCalls < 50
            override fun decode(stream: Int) { decodeCalls++ }
            override fun getResultText(stream: Int): String = "NEVER REACHED"
            override fun reset(stream: Int) {}
            override fun releaseStream(stream: Int) { released.add(stream) }
            override fun releaseRecognizer() {}
        }

        val stt = ManagedSherpaStreamingStt(backend)
        val text = stt.transcribeOneShot(
            chunks = listOf(ByteArray(4096)),
            isCancelled = { decodeCalls >= 3 },
        )
        assertEquals("", text)
        assertEquals("Decode loop must abort cooperatively on isCancelled", 3, decodeCalls)
        assertEquals("Temp stream #2 must still be released on cooperative abort", listOf(2), released)
        stt.close()
    }

    private fun pcm16Chunk(amplitude: Float, samples: Int = 2048): ByteArray {
        val value = (amplitude * 32768.0).toInt().coerceIn(-32768, 32767)
        val bytes = ByteArray(samples * 2)
        for (i in 0 until samples) {
            val s = if (i % 2 == 0) value else -value
            bytes[i * 2] = (s and 0xFF).toByte()
            bytes[i * 2 + 1] = ((s ushr 8) and 0xFF).toByte()
        }
        return bytes
    }

    @Test
    fun `RMS-gated Stage 2 blank policy rejects quiet far-field blanks and fails open on loud treadmill belt blanks`() = runBlocking {
        assertEquals(0f, WakeWordSecondStageVerifier.computePcm16Rms(emptyList()), 1e-6f)
        assertEquals(0f, WakeWordSecondStageVerifier.computePcm16Rms(listOf(ByteArray(4096))), 1e-6f)

        val quietChunks = listOf(pcm16Chunk(0.010f))
        val loudChunks = listOf(pcm16Chunk(0.090f))
        assertTrue(
            "Quiet pre-roll RMS must stay below threshold",
            WakeWordSecondStageVerifier.computePcm16Rms(quietChunks) < WakeWordSecondStageVerifier.QUIET_FAR_FIELD_RMS_THRESHOLD,
        )
        assertTrue(
            "Loud treadmill pre-roll RMS must meet or exceed threshold",
            WakeWordSecondStageVerifier.computePcm16Rms(loudChunks) >= WakeWordSecondStageVerifier.QUIET_FAR_FIELD_RMS_THRESHOLD,
        )

        // Quiet far-field pre-roll (< 0.025f RMS):
        val quietBlank = WakeWordSecondStageVerifier.verify(
            score = 0.91f,
            peekPreRoll = { quietChunks },
            transcribe = { _, _ -> "" },
            clockMs = { 10_000L },
        )
        assertFalse(quietBlank.accepted)
        assertEquals(Stage2Decision.REJECTED, quietBlank.decision)
        assertEquals("quiet_blank_rejected", quietBlank.matchReason)

        val quietShort = WakeWordSecondStageVerifier.verify(
            score = 0.91f,
            peekPreRoll = { quietChunks },
            transcribe = { _, _ -> "hi" },
            clockMs = { 10_000L },
        )
        assertFalse(quietShort.accepted)
        assertEquals(Stage2Decision.REJECTED, quietShort.decision)
        assertEquals("short_non_wake", quietShort.matchReason)

        val quietWake = WakeWordSecondStageVerifier.verify(
            score = 0.91f,
            peekPreRoll = { quietChunks },
            transcribe = { _, _ -> "hey tready" },
            clockMs = { 10_000L },
        )
        assertTrue(quietWake.accepted)
        assertEquals(Stage2Decision.ACCEPTED, quietWake.decision)
        assertEquals("wake_phonetic_match", quietWake.matchReason)

        // Loud/treadmill-belt pre-roll (>= 0.025f RMS):
        val loudBlank = WakeWordSecondStageVerifier.verify(
            score = 0.91f,
            peekPreRoll = { loudChunks },
            transcribe = { _, _ -> "" },
            clockMs = { 10_000L },
        )
        assertTrue(loudBlank.accepted)
        assertEquals(Stage2Decision.ACCEPTED, loudBlank.decision)
        assertEquals("noisy_blank_fail_open", loudBlank.matchReason)

        val loudShortStub = WakeWordSecondStageVerifier.verify(
            score = 0.91f,
            peekPreRoll = { loudChunks },
            transcribe = { _, _ -> "hi" },
            clockMs = { 10_000L },
        )
        assertTrue(loudShortStub.accepted)
        assertEquals(Stage2Decision.ACCEPTED, loudShortStub.decision)
        assertEquals("noisy_blank_fail_open", loudShortStub.matchReason)

        val loudNonWake = WakeWordSecondStageVerifier.verify(
            score = 0.91f,
            peekPreRoll = { loudChunks },
            transcribe = { _, _ -> "flying private everywhere" },
            clockMs = { 10_000L },
        )
        assertFalse(loudNonWake.accepted)
        assertEquals(Stage2Decision.REJECTED, loudNonWake.decision)
        assertEquals("non_wake_speech", loudNonWake.matchReason)
    }
}
