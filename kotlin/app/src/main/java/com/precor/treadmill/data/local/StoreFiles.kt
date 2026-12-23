package com.precor.treadmill.data.local

import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.nio.channels.FileChannel
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.nio.file.StandardOpenOption
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

sealed interface ReadResult<out T> {
    data object Missing : ReadResult<Nothing>
    data object Corrupt : ReadResult<Nothing>
    data class Ok<T>(val value: T) : ReadResult<T>
}

/** JSON files that are either the old version or the new one, never half of each. */
class StoreFiles(val json: Json) {

    inline fun <reified T> read(file: File): ReadResult<T> {
        if (!file.exists()) return ReadResult.Missing
        return runCatching { ReadResult.Ok(json.decodeFromString<T>(file.readText(Charsets.UTF_8))) }
            .getOrDefault(ReadResult.Corrupt)
    }

    /** Returns once [value] is on disk; throws [IOException], leaving the old file, if it isn't. */
    inline fun <reified T> write(file: File, value: T) =
        writeBytes(file, json.encodeToString(value).toByteArray(Charsets.UTF_8))

    fun writeBytes(file: File, bytes: ByteArray) {
        val dir = file.parentFile ?: throw IOException("No directory for $file")
        val newDirs = generateSequence(dir) { it.parentFile }.takeWhile { !it.exists() }.toList()
        if (!dir.isDirectory && !dir.mkdirs()) throw IOException("Can't create $dir")
        val tmp = File(dir, "${file.name}.tmp")
        FileOutputStream(tmp).use {
            it.write(bytes)
            it.fd.sync()
        }
        Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        syncDir(dir)
        newDirs.forEach { syncDir(it.parentFile) }
    }

    /** Makes a rename or a new file in [dir] survive a power cut, where the system allows it. */
    fun syncDir(dir: File?) {
        runCatching { FileChannel.open(dir!!.toPath(), StandardOpenOption.READ).use { it.force(true) } }
    }
}
