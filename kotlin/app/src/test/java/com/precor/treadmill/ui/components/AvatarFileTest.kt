package com.precor.treadmill.ui.components

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class AvatarFileTest {
    @get:Rule val tmp = TemporaryFolder()

    @Test fun resolvesUnderTheProfilesDirectory() {
        val dir = tmp.newFolder()
        assertEquals(File(dir, "local_store/profiles/abc123/avatar.jpg"), avatarFile(dir, "abc123"))
    }

    @Test fun refusesTraversalIds() {
        val dir = tmp.newFolder()
        for (bad in listOf("a/b", "../x", "..", "a\\b", "")) {
            assertThrows(IllegalArgumentException::class.java) { avatarFile(dir, bad) }
        }
    }

    @Test fun missingOrEmptyFileDecodesToNull() {
        val dir = tmp.newFolder()
        assertNull(decodeAvatar(dir, "nobody"))
        val f = avatarFile(dir, "empty")
        f.parentFile!!.mkdirs()
        f.writeBytes(ByteArray(0))
        assertNull(decodeAvatar(dir, "empty"))
        assertNull(decodeAvatar(dir, "../evil"))
    }
}
