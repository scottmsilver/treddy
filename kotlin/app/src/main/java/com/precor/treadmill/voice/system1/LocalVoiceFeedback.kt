package com.precor.treadmill.voice.system1

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.util.Log
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/**
 * Value-equality utterance tracker safe across Android Binder IPC callbacks.
 *
 * `TextToSpeech`'s `UtteranceProgressListener` delivers `utteranceId` as a fresh `String` instance
 * deserialized over Binder, so `AtomicReference.compareAndSet(utteranceId, null)` (which uses
 * reference identity `===`) would ALWAYS fail on a real device and leave `localTtsSpeaking` stuck
 * `true` forever. This helper compares by `String.equals()` and CAS-clears the stored reference.
 */
internal class UtteranceIdTracker {
    private val active = AtomicReference<String?>(null)

    fun setActive(utteranceId: String) {
        active.set(utteranceId)
    }

    fun isCurrent(utteranceId: String?): Boolean {
        if (utteranceId == null) return false
        val cur = active.get()
        return cur != null && cur == utteranceId
    }

    fun clearIfMatches(utteranceId: String?): Boolean {
        if (utteranceId == null) return false
        val cur = active.get()
        return cur != null && cur == utteranceId && active.compareAndSet(cur, null)
    }

    fun hasActive(): Boolean = active.get() != null

    fun clearAny(): Boolean = active.getAndSet(null) != null
}

/** Internal seam over Android [TextToSpeech] so self-healing rebind logic is 100% JVM-testable. */
internal interface TtsEngineHandle {
    val defaultEnginePackage: String?
    fun configure(
        onStart: (String?) -> Unit,
        onFinished: (String?) -> Unit,
    )
    fun speak(phrase: String, utteranceId: String): Int
    fun stop()
    fun shutdown()
}

private class AndroidTtsEngineHandle(
    private val tts: TextToSpeech,
) : TtsEngineHandle {
    override val defaultEnginePackage: String?
        get() = runCatching { tts.defaultEngine }.getOrNull()

    override fun configure(
        onStart: (String?) -> Unit,
        onFinished: (String?) -> Unit,
    ) {
        runCatching {
            tts.language = Locale.US
            tts.setSpeechRate(1.12f)
            tts.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                override fun onStart(utteranceId: String?) = onStart(utteranceId)
                override fun onDone(utteranceId: String?) = onFinished(utteranceId)
                @Deprecated("Deprecated in Android API")
                override fun onError(utteranceId: String?) = onFinished(utteranceId)
                override fun onError(utteranceId: String?, errorCode: Int) = onFinished(utteranceId)
                override fun onStop(utteranceId: String?, interrupted: Boolean) = onFinished(utteranceId)
            })
        }
    }

    override fun speak(phrase: String, utteranceId: String): Int =
        runCatching { tts.speak(phrase, TextToSpeech.QUEUE_FLUSH, null, utteranceId) }
            .getOrDefault(TextToSpeech.ERROR)

    override fun stop() {
        runCatching { tts.stop() }
    }

    override fun shutdown() {
        runCatching { tts.shutdown() }
    }
}

/**
 * Crisp local audio confirmation (subtle earcon + concise Android TextToSpeech)
 * for System 1 local commands so direct treadmill actions complete in < 250 ms
 * without ever opening a Gemini Live session.
 *
 * Notifies [onSpeechPlaybackChanged] around every spoken utterance so wake-word
 * and Silero VAD pause and reset cleanly, preventing self-triggering on speaker echo.
 *
 * Self-heals across multi-day tablet uptime when Play Store auto-updates the system
 * TTS package (`com.google.android.tts`) or when the TTS Binder disconnects: proactively
 * rebinds on TTS package updates, lazily rebinds if `speak(...)` returns `ERROR`, and
 * guards every utterance with a bounded timeout so a dead Binder can never wedge wake listening.
 */
class LocalVoiceFeedback private constructor(
    private val onSpeechPlaybackChanged: (speaking: Boolean) -> Unit,
    private val ttsFactory: (onInit: (Int) -> Unit) -> TtsEngineHandle?,
    private val playEarconAction: () -> Unit,
    private val releaseEarconAction: () -> Unit,
    private val scheduleDelayed: (delayMs: Long, action: () -> Unit) -> Unit,
    private val cancelPendingSchedules: () -> Unit,
    private val scheduleUtteranceTimeout: (delayMs: Long, action: () -> Unit) -> Unit,
    private val cancelUtteranceTimeout: () -> Unit,
    private val clockMs: () -> Long,
    registerPackageObserver: (((String) -> Unit) -> AutoCloseable?)?,
    private val ttsEnabled: Boolean = true,
) : AutoCloseable {

    companion object {
        private const val TAG = "LocalVoiceFeedback"
        internal const val EARCON_DURATION_MS = 70
        // ToneGenerator maps volume 0..100 logarithmically at 0.5 dB/step below 100
        // (45 = -27.5 dB -> 0.042 linear, effectively inaudible; 85 = -7.5 dB -> 0.42 linear).
        internal const val EARCON_VOLUME = 85
        internal const val PACKAGE_REBIND_DELAY_MS = 350L
        internal const val LAZY_REBIND_COOLDOWN_MS = 5_000L
        internal const val UTTERANCE_TIMEOUT_MS = 8_000L
        internal const val DEFAULT_GOOGLE_TTS_PACKAGE = "com.google.android.tts"

        internal fun isRelevantTtsPackage(
            packageName: String,
            activeEnginePackage: String?,
        ): Boolean {
            val pkg = packageName.trim()
            if (pkg.isEmpty()) return false
            if (!activeEnginePackage.isNullOrBlank() && pkg.equals(activeEnginePackage.trim(), ignoreCase = true)) {
                return true
            }
            if (pkg.equals(DEFAULT_GOOGLE_TTS_PACKAGE, ignoreCase = true)) return true
            return pkg.contains(".tts", ignoreCase = true) || pkg.endsWith("tts", ignoreCase = true)
        }

        private fun createAndroidPlatform(context: Context, enableTts: Boolean): PlatformHooks {
            val appCtx = context.applicationContext
            val toneGen = runCatching {
                ToneGenerator(AudioManager.STREAM_MUSIC, EARCON_VOLUME)
            }.getOrNull()
            val mainHandler = runCatching { Handler(Looper.getMainLooper()) }.getOrNull()
            val pendingRebindRunnable = AtomicReference<Runnable?>(null)
            val pendingTimeoutRunnable = AtomicReference<Runnable?>(null)
            return PlatformHooks(
                ttsFactory = { onInit ->
                    if (!enableTts) {
                        null
                    } else {
                        runCatching {
                            AndroidTtsEngineHandle(TextToSpeech(appCtx) { status -> onInit(status) })
                        }.getOrNull()
                    }
                },
                playEarcon = {
                    runCatching {
                        toneGen?.startTone(ToneGenerator.TONE_PROP_ACK, EARCON_DURATION_MS)
                    }
                },
                releaseEarcon = {
                    runCatching { toneGen?.release() }
                },
                scheduleDelayed = { delayMs, action ->
                    val r = Runnable { action() }
                    pendingRebindRunnable.getAndSet(r)?.let { prev -> mainHandler?.removeCallbacks(prev) }
                    if (mainHandler != null) {
                        mainHandler.postDelayed(r, delayMs)
                    } else {
                        action()
                    }
                },
                cancelPendingSchedules = {
                    pendingRebindRunnable.getAndSet(null)?.let { prev -> mainHandler?.removeCallbacks(prev) }
                },
                scheduleUtteranceTimeout = { delayMs, action ->
                    val r = Runnable { action() }
                    pendingTimeoutRunnable.getAndSet(r)?.let { prev -> mainHandler?.removeCallbacks(prev) }
                    mainHandler?.postDelayed(r, delayMs)
                },
                cancelUtteranceTimeout = {
                    pendingTimeoutRunnable.getAndSet(null)?.let { prev -> mainHandler?.removeCallbacks(prev) }
                },
                registerPackageObserver = { onPackageChanged ->
                    if (!enableTts) {
                        null
                    } else {
                        runCatching {
                            val receiver = object : BroadcastReceiver() {
                                override fun onReceive(ctx: Context?, intent: Intent?) {
                                    val pkg = intent?.data?.schemeSpecificPart ?: return
                                    onPackageChanged(pkg)
                                }
                            }
                            val filter = IntentFilter().apply {
                                addAction(Intent.ACTION_PACKAGE_REPLACED)
                                addAction(Intent.ACTION_PACKAGE_ADDED)
                                addAction(Intent.ACTION_PACKAGE_RESTARTED)
                                addAction(Intent.ACTION_PACKAGE_CHANGED)
                                addDataScheme("package")
                            }
                            appCtx.registerReceiver(receiver, filter)
                            AutoCloseable { runCatching { appCtx.unregisterReceiver(receiver) } }
                        }.getOrNull()
                    }
                },
            )
        }
    }

    private data class PlatformHooks(
        val ttsFactory: (onInit: (Int) -> Unit) -> TtsEngineHandle?,
        val playEarcon: () -> Unit,
        val releaseEarcon: () -> Unit,
        val scheduleDelayed: (Long, () -> Unit) -> Unit,
        val cancelPendingSchedules: () -> Unit,
        val scheduleUtteranceTimeout: (Long, () -> Unit) -> Unit,
        val cancelUtteranceTimeout: () -> Unit,
        val registerPackageObserver: ((String) -> Unit) -> AutoCloseable?,
    )

    private class BindSlot(
        val gen: Long,
        var engine: TtsEngineHandle? = null,
        var pendingStatus: Int? = null,
    )

    constructor(
        context: Context,
        onSpeechPlaybackChanged: (speaking: Boolean) -> Unit = {},
        enableTts: Boolean = true,
    ) : this(
        hooks = createAndroidPlatform(context, enableTts),
        onSpeechPlaybackChanged = onSpeechPlaybackChanged,
        ttsEnabled = enableTts,
    )

    private constructor(
        hooks: PlatformHooks,
        onSpeechPlaybackChanged: (speaking: Boolean) -> Unit,
        ttsEnabled: Boolean,
    ) : this(
        onSpeechPlaybackChanged = onSpeechPlaybackChanged,
        ttsFactory = hooks.ttsFactory,
        playEarconAction = hooks.playEarcon,
        releaseEarconAction = hooks.releaseEarcon,
        scheduleDelayed = hooks.scheduleDelayed,
        cancelPendingSchedules = hooks.cancelPendingSchedules,
        scheduleUtteranceTimeout = hooks.scheduleUtteranceTimeout,
        cancelUtteranceTimeout = hooks.cancelUtteranceTimeout,
        clockMs = { SystemClock.elapsedRealtime() },
        registerPackageObserver = hooks.registerPackageObserver,
        ttsEnabled = ttsEnabled,
    )

    internal constructor(
        onSpeechPlaybackChanged: (speaking: Boolean) -> Unit = {},
        ttsFactory: (onInit: (Int) -> Unit) -> TtsEngineHandle?,
        playEarconAction: () -> Unit = {},
        scheduleDelayed: (Long, () -> Unit) -> Unit = { _, action -> action() },
        cancelPendingSchedules: () -> Unit = {},
        scheduleUtteranceTimeout: (Long, () -> Unit) -> Unit = { _, _ -> },
        cancelUtteranceTimeout: () -> Unit = {},
        clockMs: () -> Long = { 0L },
        registerPackageObserver: (((String) -> Unit) -> AutoCloseable?)? = null,
    ) : this(
        onSpeechPlaybackChanged = onSpeechPlaybackChanged,
        ttsFactory = ttsFactory,
        playEarconAction = playEarconAction,
        releaseEarconAction = {},
        scheduleDelayed = scheduleDelayed,
        cancelPendingSchedules = cancelPendingSchedules,
        scheduleUtteranceTimeout = scheduleUtteranceTimeout,
        cancelUtteranceTimeout = cancelUtteranceTimeout,
        clockMs = clockMs,
        registerPackageObserver = registerPackageObserver,
    )

    private val ttsLock = Any()
    private val ready = AtomicBoolean(false)
    private val closed = AtomicBoolean(false)
    private val utteranceSeq = AtomicLong(0L)
    private val ttsGeneration = AtomicLong(0L)
    private val lastBindAttemptMs = AtomicLong(Long.MIN_VALUE / 4)
    private val activeUtteranceId = UtteranceIdTracker()
    @Volatile
    private var activeEnginePackage: String = DEFAULT_GOOGLE_TTS_PACKAGE
    private var tts: TtsEngineHandle? = null
    private var packageObserverHandle: AutoCloseable? = null

    /** True while an active utterance is still tracked (guards against stale Binder onStart callbacks). */
    val isSpeakingNow: Boolean get() = !closed.get() && activeUtteranceId.hasActive()

    /** True when the underlying TTS engine is bound and ready to speak. */
    val isTtsReady: Boolean get() = !closed.get() && ready.get()

    init {
        if (ttsEnabled) {
            bindTts("init")
            packageObserverHandle = registerPackageObserver?.invoke(::onPackageUpdated)
        }
    }

    private fun onPackageUpdated(packageName: String) {
        if (closed.get()) return
        if (!isRelevantTtsPackage(packageName, activeEnginePackage)) return
        ready.set(false)
        runCatching { Log.i(TAG, "TTS package updated ($packageName) — scheduling TextToSpeech rebind") }
        scheduleRebind("package_update:$packageName", delayMs = PACKAGE_REBIND_DELAY_MS)
    }

    private fun scheduleRebind(reason: String, delayMs: Long) {
        if (closed.get()) return
        scheduleDelayed(delayMs) {
            if (!closed.get()) {
                bindTts(reason)
            }
        }
    }

    private fun completeEngineInit(
        gen: Long,
        engine: TtsEngineHandle,
        status: Int,
        reason: String,
    ) {
        if (closed.get() || ttsGeneration.get() != gen) {
            engine.stop()
            engine.shutdown()
            return
        }
        if (status == TextToSpeech.SUCCESS) {
            engine.configure(
                onStart = { utteranceId ->
                    if (activeUtteranceId.isCurrent(utteranceId)) {
                        onSpeechPlaybackChanged(true)
                    }
                },
                onFinished = { utteranceId ->
                    if (activeUtteranceId.clearIfMatches(utteranceId)) {
                        cancelUtteranceTimeout()
                        onSpeechPlaybackChanged(false)
                    }
                },
            )
            engine.defaultEnginePackage?.takeIf { it.isNotBlank() }?.let { pkg ->
                activeEnginePackage = pkg
            }
            val installed = synchronized(ttsLock) {
                if (!closed.get() && ttsGeneration.get() == gen && tts === engine) {
                    ready.set(true)
                    true
                } else {
                    false
                }
            }
            if (installed) {
                runCatching { Log.i(TAG, "Local TextToSpeech confirmation engine ready (reason=$reason, gen=$gen)") }
            } else {
                engine.stop()
                engine.shutdown()
            }
        } else {
            runCatching { Log.w(TAG, "Local TextToSpeech unavailable (status=$status, reason=$reason); earcon-only mode") }
        }
    }

    private fun bindTts(reason: String) {
        if (closed.get()) return
        lastBindAttemptMs.set(clockMs())
        val gen = ttsGeneration.incrementAndGet()
        val oldEngine: TtsEngineHandle?
        synchronized(ttsLock) {
            ready.set(false)
            oldEngine = tts
            tts = null
        }
        cancelUtteranceTimeout()
        if (activeUtteranceId.clearAny()) {
            onSpeechPlaybackChanged(false)
        }
        oldEngine?.stop()
        oldEngine?.shutdown()

        val slot = BindSlot(gen = gen)
        val engine = ttsFactory { status ->
            val engineToInit = synchronized(ttsLock) {
                val e = slot.engine
                if (e == null) {
                    slot.pendingStatus = status
                    null
                } else {
                    e
                }
            }
            if (engineToInit != null) {
                completeEngineInit(slot.gen, engineToInit, status, reason)
            }
        }
        if (engine == null) {
            runCatching { Log.w(TAG, "Local TextToSpeech construction returned null (reason=$reason)") }
            return
        }
        var deferredStatus: Int? = null
        val accepted = synchronized(ttsLock) {
            if (closed.get() || ttsGeneration.get() != gen) {
                false
            } else {
                tts = engine
                slot.engine = engine
                deferredStatus = slot.pendingStatus
                slot.pendingStatus = null
                true
            }
        }
        if (!accepted) {
            engine.stop()
            engine.shutdown()
            return
        }
        deferredStatus?.let { st -> completeEngineInit(gen, engine, st, reason) }
    }

    /** Plays a brief, unobtrusive acknowledgement earcon (e.g. on wake or command acceptance). */
    fun playAckEarcon() {
        if (closed.get()) return
        playEarconAction()
    }

    /** Immediately cancels any in-flight local TTS playback (e.g. onPause or Live mic tap). */
    fun stopSpeaking() {
        cancelUtteranceTimeout()
        val wasActive = activeUtteranceId.clearAny()
        val engine = synchronized(ttsLock) { tts }
        engine?.stop()
        if (wasActive) {
            onSpeechPlaybackChanged(false)
        }
    }

    /**
     * Speaks a concise local confirmation (e.g. "4.5", "Incline 3", "Paused", "Stopped").
     *
     * @return `true` if TTS accepted the utterance and will emit `onSpeechPlaybackChanged(false)`
     *   when playback finishes; `false` if earcon-only fallback was used so the caller can re-arm
     *   wake listening immediately.
     */
    fun speakConfirmation(phrase: String): Boolean {
        if (closed.get() || phrase.isBlank()) return false
        playAckEarcon()
        if (!ttsEnabled) return false
        val engine = synchronized(ttsLock) { if (ready.get()) tts else null }
        if (engine != null) {
            val id = "sys1-${utteranceSeq.incrementAndGet()}"
            activeUtteranceId.setActive(id)
            onSpeechPlaybackChanged(true)
            val queued = engine.speak(phrase, id)
            if (queued == TextToSpeech.SUCCESS) {
                scheduleUtteranceTimeout(UTTERANCE_TIMEOUT_MS) {
                    if (!closed.get() && activeUtteranceId.clearIfMatches(id)) {
                        runCatching { Log.w(TAG, "Local TextToSpeech utterance timed out ($id) — rebinding engine") }
                        ready.set(false)
                        onSpeechPlaybackChanged(false)
                        scheduleRebind("utterance_timeout", delayMs = 0L)
                    }
                }
                return true
            }
            if (activeUtteranceId.clearIfMatches(id)) {
                onSpeechPlaybackChanged(false)
            }
            ready.set(false)
            runCatching { Log.w(TAG, "Local TextToSpeech speak failed (code=$queued) — rebinding engine") }
            scheduleRebind("speak_error", delayMs = 0L)
            return false
        }
        if (clockMs() - lastBindAttemptMs.get() >= LAZY_REBIND_COOLDOWN_MS) {
            scheduleRebind("lazy_retry", delayMs = 0L)
        }
        return false
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        cancelPendingSchedules()
        cancelUtteranceTimeout()
        runCatching { packageObserverHandle?.close() }
        packageObserverHandle = null
        val oldEngine = synchronized(ttsLock) {
            ready.set(false)
            tts.also { tts = null }
        }
        if (activeUtteranceId.clearAny()) {
            onSpeechPlaybackChanged(false)
        }
        oldEngine?.stop()
        oldEngine?.shutdown()
        releaseEarconAction()
    }
}
