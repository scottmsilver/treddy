package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import okhttp3.OkHttpClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.lang.reflect.Proxy

class BargeInAndSingleVoiceTest {

    private fun dummyApi(): TreadmillApi =
        Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            error("Unexpected API call in test: ${method.name}")
        } as TreadmillApi

    private fun newViewModel(clock: () -> Long = { 10_000L }): VoiceViewModel {
        val vm = VoiceViewModel(
            api = dummyApi(),
            okHttpClient = OkHttpClient(),
            prefs = null,
            geminiDirectClient = null,
            stopFence = StopFence(),
            clockMs = clock,
        )
        vm.setVoiceInputEnabled(true)
        return vm
    }

    @Test
    fun localBargeIn_flushesImmediately_mutesStaleTurnChunks_andUnmutesCleanlyForNextTurn() {
        var nowMs = 10_000L
        val vm = newViewModel(clock = { nowMs })
        val enqueued = mutableListOf<String>()
        vm.onEnqueuedAudioChunkForTest = { enqueued.add(it) }

        val callbacks = vm.activateLiveCallbacksForTest(initialState = VoiceState.LISTENING)

        // Turn 1 starts speaking
        callbacks.onSpeakingStart()
        assertEquals(VoiceState.SPEAKING, vm.voiceState.value)
        callbacks.onAudioChunk("chunk-a1")
        assertEquals(listOf("chunk-a1"), enqueued)

        // Local neural barge-in triggers immediately while Treddy is speaking
        nowMs = 10_256L
        vm.onLocalUserBargeIn()
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        // Trailing in-flight chunks from Turn 1 are muted instead of stuttering playback
        callbacks.onAudioChunk("chunk-a2-stale")
        callbacks.onAudioChunk("chunk-a3-stale")
        assertEquals(listOf("chunk-a1"), enqueued)

        // Server acknowledges interruption -> unmutes cleanly for Turn 2
        nowMs = 10_400L
        callbacks.onInterrupted()
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        // Turn 2 starts speaking and plays normally
        callbacks.onSpeakingStart()
        assertEquals(VoiceState.SPEAKING, vm.voiceState.value)
        callbacks.onAudioChunk("chunk-b1")
        assertEquals(listOf("chunk-a1", "chunk-b1"), enqueued)
    }

    @Test
    fun localBargeIn_lateOnSpeakingEndFromMutedTurnDoesNotClobberProcessing() {
        var nowMs = 20_000L
        val vm = newViewModel(clock = { nowMs })
        val enqueued = mutableListOf<String>()
        vm.onEnqueuedAudioChunkForTest = { enqueued.add(it) }

        val callbacks = vm.activateLiveCallbacksForTest(initialState = VoiceState.LISTENING)

        // Turn 1 starts speaking, then user barges in locally
        callbacks.onSpeakingStart()
        callbacks.onAudioChunk("chunk-a1")
        nowMs = 20_256L
        vm.onLocalUserBargeIn()
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        // User finishes speaking before Turn 1's 200ms turnComplete delay fires -> state moves to PROCESSING
        nowMs = 20_500L
        callbacks.onUserSpeechEnd()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)

        // Late onSpeakingEnd() from muted Turn 1 must unmute without clobbering PROCESSING back to LISTENING
        callbacks.onSpeakingEnd()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)

        // Next turn's audio plays cleanly (unmuted by onSpeakingEnd)
        callbacks.onSpeakingStart()
        callbacks.onAudioChunk("chunk-b1")
        assertEquals(listOf("chunk-a1", "chunk-b1"), enqueued)
    }

    @Test
    fun localBargeIn_toolCallStartDoesNotUnmuteStaleTurn1Chunks_andNextTurnSpeakingStartUnmutes() {
        val vm = newViewModel()
        val enqueued = mutableListOf<String>()
        vm.onEnqueuedAudioChunkForTest = { enqueued.add(it) }

        val callbacks = vm.activateLiveCallbacksForTest(initialState = VoiceState.LISTENING)
        callbacks.onSpeakingStart()
        vm.onLocalUserBargeIn()
        callbacks.onAudioChunk("stale-chunk-1")
        assertTrue(enqueued.isEmpty())

        callbacks.onToolCallStart()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)
        // Stale Turn 1 audio arriving during tool execution stays muted until Turn 2 onSpeakingStart()
        callbacks.onAudioChunk("stale-chunk-during-tool")
        assertTrue(enqueued.isEmpty())

        // Late onInterrupted() during tool execution / PROCESSING must not overwrite PROCESSING -> LISTENING
        callbacks.onInterrupted()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)

        callbacks.onToolCallEnd()
        callbacks.onSpeakingStart()
        callbacks.onAudioChunk("post-tool-chunk")
        assertEquals(listOf("post-tool-chunk"), enqueued)
    }

    @Test
    fun localBargeIn_staleTurnEpochCannotFlushOrMuteTurn2() {
        val vm = newViewModel()
        val enqueued = mutableListOf<String>()
        vm.onEnqueuedAudioChunkForTest = { enqueued.add(it) }

        val callbacks = vm.activateLiveCallbacksForTest(initialState = VoiceState.LISTENING)
        callbacks.onSpeakingStart()
        val turn1Epoch = vm.currentSpeakingTurnEpochForTest()

        // Turn 2 begins before a delayed audio-thread callback from Turn 1 runs
        callbacks.onSpeakingEnd()
        callbacks.onSpeakingStart()
        assertEquals(VoiceState.SPEAKING, vm.voiceState.value)
        assertTrue(vm.currentSpeakingTurnEpochForTest() > turn1Epoch)

        // Stale Turn 1 barge-in token must be completely ignored
        vm.onLocalUserBargeIn(turnEpoch = turn1Epoch)
        assertEquals(VoiceState.SPEAKING, vm.voiceState.value)
        callbacks.onAudioChunk("turn2-chunk")
        assertEquals(listOf("turn2-chunk"), enqueued)
    }

    @Test
    fun audioPlayer_flushEpochPreservesPostFlushTurn2Chunks() {
        val player = AudioPlayer(sampleRate = 24000)
        player.enqueueRawForTest(ByteArray(1200) { 1 })
        assertEquals(1200, player.queuedByteCountForTest())

        // Flush advances flushEpoch and drains pre-flush chunks
        player.flushWithoutTrackForTest()
        assertEquals(0, player.queuedByteCountForTest())

        // Turn 2 chunk enqueued right after flush() must NOT be wiped by playback thread's stale drain
        // or popped by the old sessionEpoch=0 drain loop.
        player.enqueueRawForTest(ByteArray(800) { 2 })
        assertEquals(800, player.queuedByteCountForTest())
        assertEquals(null, player.popChunkForEpochForTest(sessionEpoch = 0L))
        player.drainStaleChunksBefore(minEpoch = 1L)
        assertEquals(800, player.queuedByteCountForTest())
    }

    @Test
    fun mainActivity_disablesAndroidSystemTtsAndEnforcesActiveLiveAndHandsFreeGuards() {
        val mainActivitySrc = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        assertTrue(
            "MainActivity must construct LocalVoiceFeedback with enableTts = false so Android TTS never speaks",
            "enableTts = false" in mainActivitySrc,
        )
        assertFalse(
            "MainActivity must not invoke speakConfirmation directly",
            "speakConfirmation(" in mainActivitySrc,
        )
        assertTrue(
            "MainActivity must check outcome.succeeded before playing success ack earcon",
            "executeLocalSystem1CommandWithOutcome(" in mainActivitySrc &&
                "if (outcome.succeeded)" in mainActivitySrc,
        )
        assertTrue(
            "MainActivity must drop buffered non-safety ExecuteLocal results during active Live sessions",
            "(inActiveLiveFast || hasActiveLiveSession)" in mainActivitySrc,
        )
        assertTrue(
            "MainActivity must escalate System1Decision.SpeakStatus to Gemini Live ONLY when postWakeWord is true",
            "if (result.postWakeWord)" in mainActivitySrc.substringAfter("is System1Decision.SpeakStatus ->").substringBefore("is System1Decision.RefuseUnsafe ->") &&
                "status_query_live_voice" in mainActivitySrc,
        )
    }
}
