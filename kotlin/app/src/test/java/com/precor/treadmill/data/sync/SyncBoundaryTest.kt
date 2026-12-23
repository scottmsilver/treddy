package com.precor.treadmill.data.sync

import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Belt safety never depends on the network, and sync never sees the tablet's settings. */
class SyncBoundaryTest {
    private val main = File("src/main/java/com/precor/treadmill")

    private fun mentions(dir: String, word: String): List<String> {
        val files = File(main, dir).walk().filter { it.extension == "kt" }.toList()
        assertTrue("no sources in $dir", files.isNotEmpty())
        return files.filter { word in it.readText() }.map { it.name }
    }

    @Test
    fun ble_never_calls_sync() = assertEquals(emptyList<String>(), mentions("ble", "data.sync"))

    @Test
    fun sync_never_reads_the_tablets_settings() = assertEquals(emptyList<String>(), mentions("data/sync", "ServerPreferences"))
}
