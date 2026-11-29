package com.precor.treadmill.data.remote

import com.jakewharton.retrofit2.converter.kotlinx.serialization.asConverterFactory
import com.precor.treadmill.data.remote.models.CoachMessage
import com.precor.treadmill.data.remote.models.ServerMessage
import com.precor.treadmill.di.AppJson
import kotlinx.coroutines.runBlocking
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import retrofit2.Retrofit

/**
 * The two chat contracts, driven through the real Retrofit + the app's real Json config.
 *
 * Pi:    POST /api/chat -> 200 {"text","actions"} (the whole answer).
 * ESP32: POST /api/chat -> 202 {"text":"Thinking...","actions":[],"pending":true,"turn":N},
 *        answer later on /ws as {"type":"coach","text","actions","turn":N,"pending"};
 *        a second POST while one is in flight -> 429 {"ok":false,"text":"I am still working
 *        on the last one.","actions":[]}.
 * Bodies below are copied from hardware/Esp32Tap/.../net/coach.rs and python/server.py.
 */
class CoachChatTest {
    private lateinit var server: MockWebServer
    private lateinit var chat: CoachChat

    @Before fun setUp() {
        server = MockWebServer()
        server.start()
        val api = Retrofit.Builder()
            .baseUrl(server.url("/"))
            .addConverterFactory(AppJson.asConverterFactory("application/json".toMediaType()))
            .build()
            .create(TreadmillApi::class.java)
        chat = CoachChat(api, AppJson)
    }

    @After fun tearDown() = server.shutdown()

    private fun respond(code: Int, body: String) =
        server.enqueue(MockResponse().setResponseCode(code).setBody(body))

    private fun frame(json: String): CoachMessage {
        val msg = AppJson.decodeFromString(ServerMessage.serializer(), json)
        assertTrue("coach frame decoded as ${msg::class.simpleName}", msg is CoachMessage)
        return msg as CoachMessage
    }

    private val accepted7 = """{"text":"Thinking...","actions":[],"pending":true,"turn":7}"""
    private val answer7 = """{"type":"coach","text":"Nice pace. Speed is up.","actions":[{"name":"set_speed","args":{"mph":3.5},"result":"speed set to 3.5 mph"}],"turn":7,"pending":false}"""

    @Test fun `esp32 202 waits, then the coach frame is shown once with its actions`() = runBlocking {
        respond(202, accepted7)

        val first = chat.send("speed me up")
        assertTrue("202 must wait for the frame, got $first", first is CoachOutcome.Waiting)
        assertEquals("Thinking...", first.toastText())

        val reply = chat.onFrame(frame(answer7))
        assertEquals("Nice pace. Speed is up.", reply?.text)
        assertEquals("set_speed", reply?.actions?.single()?.name)
        assertEquals("speed set to 3.5 mph", reply?.actions?.single()?.result)

        assertNull("the same turn must not be shown twice", chat.onFrame(frame(answer7)))
    }

    @Test fun `pi 200 is the reply itself, exactly as today`() = runBlocking {
        respond(200, """{"text":"Done!","actions":[{"name":"set_incline","args":{"incline":2},"result":"Incline set to 2%"}]}""")

        val out = chat.send("hill please")
        assertTrue("got $out", out is CoachOutcome.Reply)
        out as CoachOutcome.Reply
        assertEquals("Done!", out.text)
        assertEquals("set_incline", out.actions.single().name)
        assertEquals("Done!", out.toastText())
    }

    @Test fun `429 while a reply is pending reads as still thinking, and the pending reply still lands`() = runBlocking {
        respond(202, accepted7)
        chat.send("first")
        respond(429, """{"ok":false,"text":"I am still working on the last one.","actions":[]}""")

        val second = chat.send("second")
        assertTrue("429 must be Busy, not a connection error: $second", second is CoachOutcome.Busy)
        assertEquals("I am still working on the last one.", second.toastText())

        assertEquals("Nice pace. Speed is up.", chat.onFrame(frame(answer7))?.text)
    }

    @Test fun `429 with an unreadable body is still busy, not a connection error`() = runBlocking {
        respond(429, "")
        val out = chat.send("x")
        assertTrue("got $out", out is CoachOutcome.Busy)
        assertTrue(out.toastText().isNotBlank())
    }

    @Test fun `a coach frame with no request pending is ignored`() {
        assertNull(chat.onFrame(frame(answer7)))
    }

    @Test fun `a frame for somebody else's turn is ignored while ours is pending`() = runBlocking {
        respond(202, accepted7)
        chat.send("mine")
        assertNull(chat.onFrame(frame(answer7.replace("\"turn\":7", "\"turn\":6"))))
        assertEquals("Nice pace. Speed is up.", chat.onFrame(frame(answer7))?.text)
    }

    @Test fun `a 202 with no turn accepts the next frame`() = runBlocking {
        respond(202, """{"text":"Thinking...","pending":true}""")
        chat.send("x")
        assertEquals("ok", chat.onFrame(frame("""{"type":"coach","text":"ok"}"""))?.text)
        assertNull(chat.onFrame(frame("""{"type":"coach","text":"again"}""")))
    }

    @Test fun `a frame that beats the 202 to the app is not lost`() = runBlocking {
        // The answer frame lands while the POST is still in flight on our side.
        var early: CoachOutcome.Reply? = null
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                early = chat.onFrame(frame(answer7))
                return MockResponse().setResponseCode(202).setBody(accepted7)
            }
        }
        val out = chat.send("fast one")
        assertNull("nothing is pending until the 202 names the turn", early)
        assertTrue("the buffered answer is the outcome: $out", out is CoachOutcome.Reply)
        assertEquals("Nice pace. Speed is up.", (out as CoachOutcome.Reply).text)
        assertNull(chat.onFrame(frame(answer7)))
    }

    @Test fun `a frame that beats an unnumbered 202 is not lost`() = runBlocking {
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                chat.onFrame(frame("""{"type":"coach","text":"quick"}"""))
                return MockResponse().setResponseCode(202).setBody("""{"text":"Thinking...","pending":true}""")
            }
        }
        val out = chat.send("x")
        assertEquals("quick", (out as? CoachOutcome.Reply)?.text)
        assertNull(chat.onFrame(frame("""{"type":"coach","text":"stale"}""")))
    }

    @Test fun `an answer with no text shows its action results`() = runBlocking {
        respond(202, accepted7)
        chat.send("x")
        val reply = chat.onFrame(frame("""{"type":"coach","text":"","actions":[{"name":"stop_treadmill","args":{},"result":"belt stopped"}],"turn":7}"""))
        assertEquals("belt stopped", reply?.toastText())
    }

    @Test fun `unknown fields and odd values are tolerated in the 202 and the frame`() = runBlocking {
        respond(202, """{"text":"Thinking...","actions":[],"pending":"true","turn":7,"eta_ms":900,"future":{"a":1}}""")
        assertTrue(chat.send("x") is CoachOutcome.Waiting)
        val reply = chat.onFrame(frame("""{"type":"coach","text":"hi","actions":[{"name":"n","args":{},"result":"r","extra":1},{"name":"truncated","args":{},"result":"some results did not fit and were dropped"}],"turn":7,"pending":null,"mood":"sunny"}"""))
        assertEquals("hi", reply?.text)
        assertEquals(2, reply?.actions?.size)
    }

    @Test fun `a server error is still a connection error`() = runBlocking {
        respond(500, "oops")
        assertEquals("Error connecting to AI", chat.send("x").toastText())
    }
}
