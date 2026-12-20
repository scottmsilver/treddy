package com.precor.treadmill.torture

import com.precor.treadmill.data.preferences.ServerPreferences
import kotlinx.coroutines.flow.first
import kotlinx.serialization.json.Json
import java.io.File
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter

/** Saves each run as `files/torture/<when>-<suite>.json`; returns the path. */
class ReportWriter(private val filesDir: File) {
    private val json = Json { prettyPrint = true; encodeDefaults = true }

    fun write(report: TortureReport): String {
        val dir = File(filesDir, "torture").apply { mkdirs() }
        val stamp = LocalDateTime.now().format(DateTimeFormatter.ofPattern("yyyyMMdd-HHmmss"))
        val file = File(dir, "$stamp-${report.suite}.json")
        file.writeText(json.encodeToString(TortureReport.serializer(), report))
        return "files/torture/${file.name}"
    }
}

class PrefsModeStore(private val prefs: ServerPreferences) : ModeStore {
    override suspend fun mode(): String = prefs.transportMode.first()
    override suspend fun setMode(mode: String) = prefs.setTransportMode(mode)
    override suspend fun saved(): String? = prefs.tortureSavedMode.first()
    override suspend fun setSaved(mode: String?) = prefs.setTortureSavedMode(mode)
}
