package com.precor.treadmill.ui.components

import com.precor.treadmill.data.remote.models.LogResponse
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Test

class BoardVersionLabelTest {
    private val json = Json {
        ignoreUnknownKeys = true
        coerceInputValues = true
        isLenient = true
        explicitNulls = false
    }

    private fun label(raw: String) =
        boardVersionLabel(Result.success(json.decodeFromString(LogResponse.serializer(), raw)))

    @Test
    fun `shows the commit the board reports`() {
        assertEquals("6b1376798a", label("""{"build":{"commit":"6b1376798a","elf":"7acc"},"lines":["x"]}"""))
    }

    @Test
    fun `a board older than version reporting still parses and says so`() {
        assertEquals("Too old to say", label("""{"lines":["x"],"dropped":0}"""))
        assertEquals("Too old to say", label("""{"build":null,"lines":[]}"""))
        assertEquals("Too old to say", label("""{"build":{},"lines":[]}"""))
    }

    @Test
    fun `a failed read is not reported as an old board`() {
        assertEquals("Couldn't read it", boardVersionLabel(Result.failure(IllegalStateException("timeout"))))
    }
}
