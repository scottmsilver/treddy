package com.precor.treadmill.data.local

import com.precor.treadmill.di.AppJson
import java.io.File
import java.io.IOException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class StoreFilesTest {
    @get:Rule val tmp = TemporaryFolder()
    private val files = StoreFiles(AppJson)

    @Test
    fun read_tellsMissingFromCorrupt() {
        val f = File(tmp.root, "a.json")
        assertTrue(files.read<List<String>>(f) is ReadResult.Missing)
        f.writeText("[\"x\"")
        assertTrue(files.read<List<String>>(f) is ReadResult.Corrupt)
        f.writeText("")
        assertTrue(files.read<List<String>>(f) is ReadResult.Corrupt)
        files.write(f, listOf("x"))
        assertEquals(listOf("x"), (files.read<List<String>>(f) as ReadResult.Ok).value)
    }

    @Test
    fun write_throwsWhenItCannotSave_andKeepsTheOldFile() {
        val f = File(tmp.root, "a.json")
        files.write(f, listOf("old"))
        File(tmp.root, "a.json.tmp").mkdirs()
        assertThrows(IOException::class.java) { files.write(f, listOf("new")) }
        assertEquals(listOf("old"), (files.read<List<String>>(f) as ReadResult.Ok).value)
    }

    @Test
    fun aTornTmpIsIgnored() {
        val f = File(tmp.root, "a.json")
        files.write(f, listOf("good"))
        File(tmp.root, "a.json.tmp").writeText("[\"to")
        assertEquals(listOf("good"), (files.read<List<String>>(f) as ReadResult.Ok).value)
    }
}
