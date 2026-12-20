package com.precor.treadmill.torture

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicBoolean

/** Ways to make the app busy, each stopped by cancelling or closing what it returns. */
object Load {
    /** Every core spinning on low-priority threads: the app competes for CPU as it would with a heavy page. */
    fun cpu(threads: Int = Runtime.getRuntime().availableProcessors()): AutoCloseable {
        val on = AtomicBoolean(true)
        repeat(threads) { n ->
            Thread({
                var x = 0L
                while (on.get()) x = x * 31 + 7
                if (x == 42L) println() // keep the loop from being optimised away
            }, "torture-cpu-$n").apply { priority = Thread.MIN_PRIORITY; isDaemon = true }.start()
        }
        return AutoCloseable { on.set(false) }
    }

    /** Back-to-back board log reads: bulk traffic queued behind and alongside the keep-alives. */
    fun flood(scope: CoroutineScope, link: TortureLink): Job = scope.launch {
        while (isActive) {
            runCatching { link.fetchLog(20) }
            delay(10L)
        }
    }
}
